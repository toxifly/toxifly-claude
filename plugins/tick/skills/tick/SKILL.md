---
name: tick
description: Wait on long-running work (training, evaluations, builds, other machines, other sessions' reports) without polling by hand. A background tick polls for free and wakes this session with one line only when something finished, failed, crashed, hung, went idle, is late, or the prompt cache needs keeping warm. Use whenever you would otherwise schedule check-ins, run /loop or ScheduleWakeup for monitoring, or "check back in N minutes" on running jobs.
---

# tick: event-driven check-ins

`tick` (plugin `tick@toxifly-claude`) polls the jobs in this session's watch file at no token cost and exits with one line, which wakes you:

- `NOTHING …`: the keep-warm timer ran out and nothing happened.
- `DUE …`: the line names what needs you: a `done`/`fail`/error line, a process gone, a hang (silent log, or no `progress` line, past a limit learned from the job's rhythm), a job or GPU idle, an `eta` missed or one the measured pace can't meet, a `[[due]]` time, inbox files, or a host unreachable.

Each condition is reported once and re-arms when it clears (`tick check` lists the active ones). A `done` job stays quiet until it is evidently running again: its log rewritten from the start (a rotated log or a file rewritten whole with the same done line doesn't count), or its tmux session recreated; then its next `done` line is reported again (`tick check` warns when a done job's session is newer or its log is written well after the done line without that). The tick also picks its sleep: it wakes every 54 minutes to keep the prompt cache warm while the next expected event is near, and sleeps through idle compaction when it is far.

## Setup

Run each long job in its own tmux session named after it, not in another Claude session or a waiting subagent: anyone can `tmux attach`, and the tick reads its CPU load from the process tree. Only the session that owns the work runs a tick; stop any `/loop` or `ScheduleWakeup` for the same jobs.

1. `tick init` prints the watch file path; its comments document every field. Add one `[[watch]]` per job, a `[[gpu]]` per machine whose GPU must stay busy, and a `[[due]]` for expected events that aren't a log line. Read the job's log before choosing patterns:
   - `log`: a glob covering every stage's files, not only the driver's log.
   - `progress`: a line printed only when work completes, never a heartbeat or elapsed line on a timer (those keep a hung job's log growing).
   - `count`: the done/total line, from which the tick measures the pace and projects the finish (`count_total` if the job stops before the printed total).
   - `tmux` or `pgrep`, and an `eta` (below).
2. `tick check` probes once without consuming events and warns about every weak spot. Fix each warning, or add it to the job's `skip_checks` with a comment saying why.
3. Start `tick run` with the Bash tool, `run_in_background: true`. With no watch file or nothing in it, it stops at once with a `STOPPED` line.

The watch file belongs to the session id. A continued conversation gets a new id: `tick run`, `check` and `init` then name the earlier session's watch file (same project, changed within 48 h), and `tick adopt [<id>]` copies it and its state here (the id is required when this session's project can't be told).

## ETAs

An `eta` sets how long you sleep and when a job is late, so it comes from measurement, never a guess: the tick's projection (`done ~HH:MM` in `tick check`, after 40 minutes of watching), plus the measured times of the same steps in an earlier run for work the count doesn't cover. With neither, leave `eta` out and say it is unknown. Report every ETA with its basis ("~17:50: 61 tasks/h over 3 h, 1,076 left").

## On every wake

In one message, run `tick last` in the foreground and `tick run` in the background.

- **`NOTHING`**: reply with that line verbatim; read and run nothing else.
- **`STOPPED`**: there was nothing to watch; adopt or fill the watch file as the line says, or leave the tick off and say so.
- **`DUE`**: check what it names (`tick check`, the logs, the run's own status tools), act within the authority the user gave you, update the watch file (next stage's `done` and `eta`, finished jobs removed), and report in plain words.
  - Hang or error lines: read the log tail and process state (`py-spy dump`, `top -p`) first, then decide whether the job needs stopping, restarting or changing, or the watch needs tuning for a phase that is legitimately slow, silent or CPU-only. Never just silence the alarm.
  - Late projection: re-measure, update the `eta`, and tell the user what the new time changes.

The watch file is the state: keep it current instead of restating it in prompts. When nothing runs or is queued, don't restart the tick, and say so. A user message doesn't stop the tick; restart it only if it is gone.
