"""claude-tick: a background waiter that wakes a Claude Code or Codex session with one line.

  tick run     poll until something needs the session, then print one line and exit; in
               Codex it detaches and queues its line into the session (`--foreground` not)
  tick last    print the line of the last finished run
  tick check   one poll on a copy of the state, full detail (consumes nothing)
  tick plan    the keep-warm vs sleep decision with its numbers
  tick init    create the watch file for this session and print its path
  tick adopt [ID]  copy the watch file (and state) of an earlier session, by default the
               most recent one of the same project, e.g. after the conversation was continued
  tick hook    the stop guard (a Stop hook): refuse the end of a turn while the watch file
               has pending entries and the session's tick ended without being turned off
  tick off     stop this session's tick on purpose (the stop guard then stays quiet)
"""
import argparse
import copy
import json
import os
import shutil
import signal
import sys
import time
import tomllib
import traceback
from collections import defaultdict
from pathlib import Path

from . import agent, cost, probe
from .watch import (DEFAULTS, Evaluator, hhmm, inbox_key, pace_text, patterns, span,
                    unknown_fields, wid)

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "examples" / "watch.toml"
SIBLING_H = 48
# Codex's default prompt cache on GPT-5.6 and later lives at least 30 minutes; a quiet
# wake there is one request (the queued line in, the line back out): measured ~140 new
# input and ~50 output tokens at low effort, so 1k leaves room for reasoning.
CODEX_KEEP_WARM_S = 1500
CODEX_QUIET_WAKE = 1000
BUSY_S = 300


def state_root():
    return Path(os.environ.get("CLAUDE_TICK_HOME") or os.path.expanduser("~/.local/state/claude-tick"))


def state_dir(session):
    d = state_root() / session
    d.mkdir(parents=True, exist_ok=True)
    return d


def project_of(session):
    """The project of a session's transcript (Claude's or Codex's), None when there is none."""
    return agent.project_key(agent.transcript_path(session))


def siblings(session):
    """Other sessions' watch files changed within SIBLING_H hours: whether this session's
    project is known, and (session, age in seconds) pairs, newest first. A continued
    conversation gets a new session id, so its watch file stays behind under the old one.
    When the project is known, only sessions of the same project count."""
    mine, found = project_of(session), []
    for d in state_root().iterdir():
        w = d / "watch.toml"
        if d.name == session or not w.is_file():
            continue
        age = time.time() - w.stat().st_mtime
        if age <= SIBLING_H * 3600 and (mine is None or project_of(d.name) == mine):
            found.append((d.name, age))
    return mine is not None, sorted(found, key=lambda x: x[1])


def sibling_help(session):
    """The adopt suggestion, None when no other session has a recent watch file."""
    known, found = siblings(session)
    if not found:
        return None
    if known:
        name, age = found[0]
        return (f"session {name} has one, changed {span(age)} ago (continued conversation?): "
                f"`tick adopt {name}` copies it here")
    recent = ", ".join(f"{name} ({span(age)} ago)" for name, age in found[:3])
    return (f"this session's project is unknown; recent watch files of any project: {recent}: "
            f"`tick adopt <id>` copies the one that belongs here")


GUARD_H = 24


def pending(cfg, st):
    """Names of what is still to come: watches not done, not failed and not with their process gone,
    and unfired [[due]]s. A [[gpu]] rule alone never ends, so it doesn't count."""
    jobs, latched = st.get("jobs", {}), set(st.get("latched", []))
    ended = lambda w: jobs.get(wid(w), {}).get("done") or jobs.get(wid(w), {}).get("failed") or any(
        f"{k}:{w['name']}" in latched for k in ("tmux", "pgrep"))
    return ([w["name"] for w in cfg.get("watch", []) if not ended(w)]
            + unfired_dues(cfg, st))


def unfired_dues(cfg, st):
    fired = st.get("fired", {})
    return [d["what"] for d in cfg.get("due", []) if f"{d['at']}|{d['what']}" not in fired]


def watched(cfg, st):
    """True when the watch file has something to wait for."""
    return bool(cfg.get("watch") or cfg.get("gpu") or unfired_dues(cfg, st))


def cmd_adopt(sd, session, source):
    """Copy another session's watch file and state here; never over an edited watch file."""
    watch = sd / "watch.toml"
    if watch.exists() and watch.read_text() != TEMPLATE.read_text():
        sys.exit(f"{watch} exists and was edited; remove it first to adopt another one")
    if not source:
        known, found = siblings(session)
        if not found:
            sys.exit(f"no other session of this project changed its watch file within {SIBLING_H} h")
        if not known:
            sys.exit(sibling_help(session))
        source = found[0][0]
    src = state_root() / source
    if source == session or not (src / "watch.toml").is_file():
        sys.exit(f"no watch file in session {source}")
    for name in ("watch.toml", "state.json"):
        if (src / name).is_file():
            shutil.copyfile(src / name, sd / name)
    print(f"copied the watch file of session {source} to {watch}; start `tick run` here, "
          f"and stop the old session's tick if it still runs")


def load_cfg(sd, which=None):
    with open(sd / "watch.toml", "rb") as f:
        cfg = tomllib.load(f)
    tool_defaults = ({"keep_warm_s": CODEX_KEEP_WARM_S, "quiet_wake_tokens": CODEX_QUIET_WAKE}
                     if (which or agent.tool()) == agent.CODEX else {})
    cfg["settings"] = {**DEFAULTS, **tool_defaults, **cfg.get("settings", {})}
    for table, needed in (("watch", ("name",)), ("due", ("at", "what"))):
        if any(key not in row for row in cfg.get(table, []) for key in needed):
            raise ValueError("; ".join([f"every [[{table}]] needs `{'` and `'.join(needed)}`",
                                        *unknown_fields(cfg)]))
    return cfg


def load_state(sd):
    try:
        return json.loads((sd / "state.json").read_text())
    except (OSError, ValueError):
        return {}


def save_state(sd, st):
    tmp = sd / "state.json.tmp"
    tmp.write_text(json.dumps(st))
    tmp.replace(sd / "state.json")


def host_of(item):
    return item.get("host") or "local"


def prune(cfg, st):
    """Forget jobs and hosts that are no longer watched."""
    watches = cfg.get("watch", [])
    names = {w["name"] for w in watches}
    hosts = {host_of(x) for x in watches + cfg.get("gpu", [])}
    st["jobs"] = {k: v for k, v in st.get("jobs", {}).items() if k in {wid(w) for w in watches}}
    st["hosts"] = {k: v for k, v in st.get("hosts", {}).items() if k in hosts}
    inboxes = {inbox_key(w) for w in watches if w.get("inbox")}
    st["inboxes"] = {k: v for k, v in st.get("inboxes", {}).items() if k in inboxes}
    owner = lambda k: k.split(":", 1)[1].split("#")[0]
    st["latched"] = [k for k in st.get("latched", []) if owner(k) in names | hosts]


def poll(cfg, st, now):
    """One probe per host; returns the evaluator and a short status per item."""
    ev = Evaluator(cfg, st, now)
    unknown = unknown_fields(cfg)  # each reported once, again only after it was mended
    ev.events += [msg for msg in unknown if msg not in st.get("unknown", [])]
    st["unknown"] = unknown
    by_host = defaultdict(list)
    for w in cfg.get("watch", []):
        by_host[host_of(w)].append(w)
        if w.get("inbox"):  # a new or renamed watch starts from the last poll
            st.setdefault("inboxes", {}).setdefault(inbox_key(w), {"since": st.get("inbox_since", now)})
    gpu_rules = {host_of(g): g for g in cfg.get("gpu", [])}
    for h in gpu_rules:
        by_host.setdefault(h, [])
    status = {}
    for host, watches in by_host.items():
        spec = {"jobs": {
            str(i): {"log": w.get("log"), **{k: st["jobs"].get(wid(w), {}).get(k)
                                              for k in ("offs", "heads", "paths")},
                     "pats": patterns(w), "activity": w.get("activity"), "tmux": w.get("tmux"),
                     "pgrep": w.get("pgrep"), "inbox": w.get("inbox")}
            for i, w in enumerate(watches)}}
        res = probe.run(host, spec)
        ev.host_result(host, res is not None)
        if res is None:
            status[host] = "unreachable"
            continue
        host_gpu = max((u for _, u in res["gpu"]), default=None)
        busy = [w["name"] for i, w in enumerate(watches)
                if (ev.job(w, res["jobs"].get(str(i), {}), host_gpu) or 0) >= cfg["settings"]["busy_cores"]]
        if host in gpu_rules:
            ev.gpus(host, gpu_rules[host], res["gpu"], busy)
    st["inbox_since"] = now
    ev.dues(cfg.get("due", []))
    return ev, {**status, **ev.status}


def decide(cfg, st, session, now):
    s = cfg["settings"]
    t, what = Evaluator(cfg, st, now).next_expected()
    max_sleep = s["max_sleep_h"] * 3600
    wait = min(t - now, max_sleep) if t else max_sleep
    which = agent.tool()
    p = cost.plan(cost.read_session(session, which), wait, s["keep_warm_s"], s["quiet_wake_tokens"],
                  cost.idle_compaction_threshold(which), s["keep_warm_bias"])
    cap = s["keep_warm_s"] if p.keep_warm or wait <= s["keep_warm_s"] else wait
    nxt = f"next {hhmm(t)} {what} ({span(t - now)})" if t else "nothing expected"
    return cap, p, nxt


def running_pid(sd):
    """The pid of this session's `tick run` when it still runs (any version's copy)."""
    try:
        pid = int((sd / "tick.pid").read_text())
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().decode().split("\0")
    except (OSError, ValueError):
        return None
    if "run" in argv and any(Path(a).name in ("tick", "tick.py") for a in argv[:2]):
        return pid
    return None


def stop_previous(sd):
    """Stop this session's earlier `tick run`, however it was launched."""
    pid = running_pid(sd)
    if pid and pid != os.getpid():
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    (sd / "tick.pid").write_text(str(os.getpid()))


def finish(sd, line):
    (sd / "last").write_text(line + "\n")
    with open(sd / "history.log", "a") as f:
        f.write(line + "\n")
    return line


def status_line(status):
    return ", ".join(f"{k} {v}" for k, v in status.items())


def nothing_to_watch(sd, cfg):
    return "; ".join(["the watch file has no [[watch]], [[gpu]] or pending [[due]] entry: "
                      f"add one to {sd / 'watch.toml'}", *unknown_fields(cfg)])


def stopped(sd, msg):
    """`tick run` with nothing to wait for: say so at once instead of sleeping."""
    print(finish(sd, f"STOPPED {hhmm(time.time())} | {msg}"))
    sys.exit(2)


def nothing_line(sd, cfg, t):
    return finish(sd, f"STOPPED {hhmm(t)} | {nothing_to_watch(sd, cfg)}")


def cmd_run(sd, session, foreground=False):
    if agent.tool() == agent.CODEX and not foreground:
        return cmd_run_codex(sd, session)
    line = run_once(sd, session)
    print(line)
    if line.startswith("STOPPED"):
        sys.exit(2)


def cmd_run_codex(sd, session):
    """Codex can't wake on a background command's exit: detach, and queue each line into the
    session. After a NOTHING the tick goes on by itself, so a keep-warm wake costs one short
    reply; after a DUE or STOPPED it ends and the session restarts it."""
    cfg = load_cfg(sd)
    if not watched(cfg, load_state(sd)):
        stopped(sd, nothing_to_watch(sd, cfg))
    transcript = agent.transcript_path(session, agent.CODEX)
    problem = agent.preflight() or (not transcript and (
        f"no rollout for thread {session} under {agent.codex_home()}, so the tick can't tell "
        f"whether the session takes its lines"))
    log = sd / "tick.log"
    problem = problem or agent.detach(log, lambda: stop_previous(sd))
    if problem == "child":
        codex_loop(sd, session, transcript)
    if problem:
        sys.exit(f"tick run failed: {problem}")
    print(f"tick runs detached for Codex session {session}: it queues its line into this "
          f"session when something needs you (log {log}). End the turn.")


def codex_loop(sd, session, transcript):
    """The detached tick: queue each line; go on after a NOTHING, end after anything else
    (a crash ends it with a DUE line). A NOTHING is not queued while the last one is still
    unanswered (the rollout hasn't grown: the thread is closed, or one long command runs;
    queueing into a closed thread doesn't grow its rollout, measured), nor while the
    session works on its own (rollout written in the last 5 minutes, not just in answer to
    the last line): the cache is warm then, and the line would only wait for the turn."""
    unanswered, queued_at = None, time.time()  # writes before the start are not "working"
    try:
        while True:
            line = run_once(sd, session)
            if line.startswith("NOTHING"):
                transcript = agent.transcript_path(session, agent.CODEX) or transcript
                size, written = agent.size(transcript) or 0, agent.mtime(transcript)
                if unanswered is not None and size <= unanswered:
                    continue
                unanswered = None
                if time.time() - written < BUSY_S and written - queued_at > BUSY_S / 5:
                    continue
                unanswered = size
            print(line, flush=True)
            queued_at = time.time()
            err = agent.queue(session, line)
            if err:  # nothing can wake the session now; the stop guard tells it next turn
                finish(sd, f"DUE {hhmm(time.time())} | the tick ended: could not queue "
                           f"`{line[:80]}`: {err}")
                break
            if not line.startswith("NOTHING"):
                break
    except Exception as e:
        traceback.print_exc()
        agent.queue(session, finish(sd, f"DUE {hhmm(time.time())} | the detached tick crashed: "
                                        f"{type(e).__name__}: {e}"), tries=1)
    finally:
        os._exit(0)


def run_once(sd, session):
    """Poll until something needs the session; returns the line (also kept in `last`)."""
    stop_previous(sd)
    st, t0 = load_state(sd), time.time()
    cfg = load_cfg(sd)
    if not watched(cfg, st):
        return nothing_line(sd, cfg, t0)
    prune(cfg, st)
    cap, p, nxt = decide(cfg, st, session, t0)
    soft, soft_since = [], None
    while True:
        now = time.time()
        try:
            cfg = load_cfg(sd)
        except (OSError, ValueError) as e:
            return finish(sd, f"DUE {hhmm(now)} | watch.toml unreadable: {e}")
        if not watched(cfg, st):
            return nothing_line(sd, cfg, now)
        ev, status = poll(cfg, st, now)
        save_state(sd, st)
        if ev.soft:
            soft += ev.soft
            soft_since = soft_since or now
        timed_out = now - t0 >= cap
        if ev.events or (soft and (now - soft_since >= cfg["settings"]["settle_s"] or timed_out)):
            return finish(sd, " | ".join([f"DUE {hhmm(now)}", *ev.events, *soft]))
        if timed_out:
            parts = [status_line(status), nxt, p.summary()]
            return finish(sd, " | ".join([f"NOTHING {hhmm(now)}", *filter(None, parts)]))
        time.sleep(max(1, min(cfg["settings"]["poll_s"], cap - (now - t0))))


def review(w):
    """Watch-file gaps that let a hang or a wrong ETA slip through. `skip_checks` in the
    watch entry lists the ones that don't apply."""
    checks = {
        "progress": w.get("log") and not w.get("progress") and
        "no `progress`: a heartbeat line keeps the log growing through a hang; "
        "match a line printed only when work completes",
        "count": w.get("log") and not w.get("count") and
        "no `count`: the finish can't be projected nor the `eta` checked; "
        "match the job's done/total line",
        "eta": not w.get("eta") and not w.get("done") and
        "no `eta` or `done`: nothing marks the end of this job",
        "process": not (w.get("tmux") or w.get("pgrep")) and
        "no `tmux` or `pgrep`: a crash, an idle process or its CPU load can't be seen",
    }
    skip = set(w.get("skip_checks", []))
    return [f"{msg} (skip_checks = [\"{k}\"] if it doesn't apply)"
            for k, msg in checks.items() if msg and k not in skip]


def cmd_check(sd, session):
    cfg, now = load_cfg(sd), time.time()
    st = copy.deepcopy(load_state(sd))
    prune(cfg, st)
    ev, status = poll(cfg, st, now)
    cap, p, nxt = decide(cfg, st, session, now)
    print(f"{hhmm(now)} | {status_line(status)}")
    for w in cfg.get("watch", []):
        js = st["jobs"].get(wid(w), {})
        parts = [w["name"], "done" if js.get("done") else "", pace_text(js)]
        for key, label in (("silence", "quiet"), ("progress", "since progress")):
            g = js.get(key, {})
            if g.get("last"):
                gap = f", longest normal gap {span(max(g['gaps']))}" if g.get("gaps") else ""
                parts.append(f"{label} {span(now - g['last'])}{gap}")
        print("  " + ", ".join(filter(None, parts)))
        if w["name"] in ev.rearmed:
            print(f"    re-armed: {ev.rearmed[w['name']]}")
        if w["name"] in ev.stale:
            print(f"    warning: {ev.stale[w['name']]}: running again? A restarted job "
                  f"re-arms when its log is rewritten from the start or its tmux session recreated")
        for problem in review(w):
            print(f"    warning: {problem}")
    unknown = unknown_fields(cfg)
    for msg in unknown:
        print(f"  warning: {msg}")
    new = [e for e in ev.events + ev.soft if e not in unknown]
    print("  new since the last poll: " + ("; ".join(new) or "nothing"))
    print("  active conditions: " + (", ".join(st["latched"]) or "none"))
    print(f"  {nxt} | {p.summary()} | sleep cap {span(cap)}")


def start_hint(which):
    if which == agent.CODEX:
        return "run `tick run` (it detaches itself and queues its line into this session)"
    return "start `tick run` with the Bash tool, run_in_background: true"


def cmd_hook():
    """Stop hook for Claude Code and Codex (both send session_id and stop_hook_active on
    stdin and take {"decision": "block", "reason": ...} as "continue with this prompt").
    Refuses the end of a turn once when the watch file has something pending and no tick
    runs for the session; silent otherwise, and on any error."""
    try:
        data = json.load(sys.stdin)
        session = data.get("session_id")
        if data.get("hook_event_name") != "Stop" or data.get("stop_hook_active") or not session:
            return
        sd = state_root() / session
        which = agent.CODEX if Path(data.get("transcript_path") or "").name.startswith(
            "rollout-") else agent.CLAUDE
        watch, last = sd / "watch.toml", sd / "last"
        # Only a session whose tick ran lately and wasn't turned off (STOPPED): a fresh
        # template, an old watch file or a deliberate stop never holds a turn.
        if (not watch.is_file() or not last.is_file() or running_pid(sd)
                or time.time() - last.stat().st_mtime > GUARD_H * 3600
                or last.read_text().startswith("STOPPED")
                or watch.read_text() == TEMPLATE.read_text()):
            return
        todo = pending(load_cfg(sd), load_state(sd))
    except Exception:  # a broken hook must never trap the session
        return
    if todo:
        print(json.dumps({"decision": "block", "reason": (
            f"tick stop guard: the watch file {sd / 'watch.toml'} has pending entries "
            f"({', '.join(todo[:5])}) but no tick runs for this session, so nothing will wake "
            f"you when they finish. {start_hint(which).capitalize()}; or remove the finished or "
            f"failed entries from the watch file; or, to leave the tick off on purpose, run "
            f"`tick off`. Then end the turn.")}))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="tick", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["run", "last", "check", "plan", "init", "path", "adopt",
                                        "hook", "off"])
    ap.add_argument("source", nargs="?", help="for adopt: the session id to copy from")
    ap.add_argument("--session", default=agent.session_id())
    ap.add_argument("--foreground", action="store_true",
                    help="for run in Codex: stay in the foreground and print the line")
    a = ap.parse_args(argv)
    if a.command == "hook":
        return cmd_hook()
    if not a.session:
        sys.exit("no session id: run inside a Claude Code or Codex session or pass --session")
    sd = state_dir(a.session)
    watch = sd / "watch.toml"
    if a.command == "adopt":
        cmd_adopt(sd, a.session, a.source)
    elif a.command in ("init", "path"):
        if a.command == "init" and not watch.exists():
            hint = sibling_help(a.session)
            if hint:
                print(f"note: {hint}, in place of this template", file=sys.stderr)
            watch.write_text(TEMPLATE.read_text())
        print(watch)
    elif a.command == "off":
        pid = running_pid(sd)
        if pid:  # wait for it, so its last line can't land after ours
            os.kill(pid, signal.SIGTERM)
            end = time.time() + 10
            while running_pid(sd) == pid and time.time() < end:
                time.sleep(0.1)
        print(finish(sd, f"STOPPED {hhmm(time.time())} | turned off by the session"))
    elif a.command == "last":
        print((sd / "last").read_text().strip() if (sd / "last").exists() else "no run yet")
    elif not watch.exists():
        hint = sibling_help(a.session)
        msg = f"no watch file for session {a.session}; " + (
            f"{hint}, or `tick init` starts a new one" if hint else f"run `tick init` and edit {watch}")
        if a.command == "run":
            stopped(sd, msg)
        sys.exit(msg)
    elif a.command == "run":
        cmd_run(sd, a.session, a.foreground)
    elif a.command == "check":
        cmd_check(sd, a.session)
    else:
        cap, p, nxt = decide(load_cfg(sd), load_state(sd), a.session, time.time())
        print(f"{nxt} | {p.summary()} | sleep cap {span(cap)}")


if __name__ == "__main__":
    main()
