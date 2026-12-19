"""Which coding agent runs this session (Claude Code or Codex CLI), its session id, its
transcript, and how a finished tick reaches it.

Claude Code runs `tick run` as a background command and starts a turn when it exits.
Codex CLI has no such wake: its shell tool ends the commands a turn started (a process that
leaves its session survives), and an idle session takes a new turn only from a message queued
into it with `codex queue --thread <id> --message <text>` (a message queued during a turn
waits for that turn to end). So in Codex, `tick run` detaches itself and queues its line.
"""
import functools
import glob
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

CLAUDE, CODEX = "claude", "codex"


def nearest_agent(pid=None):
    """The closest ancestor process that is `claude` or `codex`, None when there is none or
    /proc can't tell. Each tool's variables leak into the other when one is started from
    the other's shell, so the process tree decides, not the environment."""
    pid = pid or os.getpid()
    for _ in range(64):
        try:
            with open(f"/proc/{pid}/stat") as f:
                stat = f.read()
        except OSError:
            return None
        comm = stat[stat.index("(") + 1:stat.rindex(")")]
        if comm in (CLAUDE, CODEX):
            return comm
        pid = int(stat[stat.rindex(")") + 2:].split()[1])
        if pid <= 1:
            return None
    return None


@functools.cache
def tool():
    """TICK_TOOL if set; else the nearest ancestor agent, when its variable is set; else
    CODEX_THREAD_ID (set in every command Codex runs) over CLAUDE_CODE_SESSION_ID."""
    if os.environ.get("TICK_TOOL") in (CLAUDE, CODEX):
        return os.environ["TICK_TOOL"]
    near = nearest_agent()
    if near and os.environ.get("CODEX_THREAD_ID" if near == CODEX else "CLAUDE_CODE_SESSION_ID"):
        return near
    return CODEX if os.environ.get("CODEX_THREAD_ID") else CLAUDE


def session_id(which=None):
    which = which or tool()
    return os.environ.get("CODEX_THREAD_ID" if which == CODEX else "CLAUDE_CODE_SESSION_ID")


def codex_home():
    return Path(os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"))


def transcript_path(session, which=None):
    """The session's transcript: Claude's `<project>/<id>.jsonl`, or Codex's rollout file.
    Without `which`, either tool's (a watch file may be adopted across tools)."""
    pats = []
    if which in (None, CLAUDE):
        pats.append(os.path.expanduser(f"~/.claude/projects/*/{session}.jsonl"))
    if which in (None, CODEX):
        pats += [str(codex_home() / "sessions" / "*" / "*" / "*" / f"rollout-*-{session}.jsonl"),
                 str(codex_home() / "archived_sessions" / f"rollout-*-{session}.jsonl")]
    hits = [h for p in pats for h in glob.glob(p)]
    return max(hits, key=os.path.getmtime) if hits else None


def project_key(path):
    """A comparable project name for a transcript: Claude's project directory name, or a
    Codex rollout's working directory encoded the same way (non-alphanumerics to '-')."""
    if not path:
        return None
    if not Path(path).name.startswith("rollout-"):
        return Path(path).parent.name
    try:
        with open(path, errors="replace") as f:
            cwd = json.loads(f.readline()).get("payload", {}).get("cwd")
    except (OSError, ValueError):
        return None
    return re.sub(r"[^A-Za-z0-9]", "-", cwd) if cwd else None


def codex_bin():
    return os.environ.get("TICK_CODEX_BIN") or "codex"


WAKE_NOTE = ("(queued by this session's tick, not by the user; tick skill: on NOTHING reply with "
             "that line only, the tick keeps running; on DUE or STOPPED handle it, then `tick run`)")


SANDBOX_HINT = ("under a Codex sandbox, `tick` needs an exec-policy rule that runs it outside the "
                "sandbox: prefix_rule(pattern=[\"tick\"], decision=\"allow\") in ~/.codex/rules/ or the "
                "project's .codex/rules/")


def preflight():
    """Why `codex queue` can't work from here (it writes Codex's state database), or None."""
    home = codex_home()
    try:  # really write: access(W_OK) doesn't see Landlock, which Codex's sandbox uses
        fd, probe = tempfile.mkstemp(prefix=".tick-probe-", dir=home)
        os.close(fd)
        os.unlink(probe)
        for db in home.glob("state_*.sqlite"):
            os.close(os.open(db, os.O_RDWR))
    except OSError as e:
        return f"can't write Codex's state ({e}), so `codex queue` would fail; {SANDBOX_HINT}"
    return None


def queue(session, line, tries=3, wait_s=None):
    """Queue the tick's line into the Codex session (a few tries); None when Codex accepted
    it, else the error. Plain `codex queue` doesn't resume a closed thread: the message
    waits and replays when the thread is resumed."""
    err, wait_s = None, wait_s or float(os.environ.get("TICK_QUEUE_RETRY_S", 30))
    for i in range(tries):
        try:
            p = subprocess.run([codex_bin(), "queue", "--thread", session,
                                "--message", f"tick: {line}\n{WAKE_NOTE}"],
                               capture_output=True, text=True, timeout=120)
            if p.returncode == 0:
                return None
            err = f"codex queue exited {p.returncode}: {p.stderr.strip()[-300:]}"
        except (OSError, subprocess.TimeoutExpired) as e:
            err = f"codex queue failed: {e}"
        print(err, flush=True)
        if i + 1 < tries:
            time.sleep(wait_s)
    return err


def size(path):
    try:
        return os.path.getsize(path) if path else None
    except OSError:
        return None


def mtime(path):
    try:
        return os.path.getmtime(path) if path else 0
    except OSError:
        return 0


def detach(log, ready):
    """Fork into a new session with stdio on `log`. In the detached child, calls ready()
    and returns None. In the parent, returns once the child is out of the caller's session
    (so Codex's end-of-command cleanup can't reach it) and has run ready(): None then, or
    the error that stopped it."""
    r, w = os.pipe()
    pid = os.fork()
    if pid:
        os.close(w)
        os.waitpid(pid, 0)
        with os.fdopen(r) as f:
            msg = f.read()
        return None if msg == "ok" else (msg or "the detached tick died before it started")
    os.close(r)
    try:
        os.setsid()
        if os.fork():
            os._exit(0)
        fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        null = os.open(os.devnull, os.O_RDONLY)
        ready()
        os.dup2(null, 0)
        os.dup2(fd, 1)
        os.dup2(fd, 2)
        os.close(fd)
        os.close(null)
        os.write(w, b"ok")
    except BaseException as e:  # tell the parent, never fall back into its code
        os.write(w, f"{type(e).__name__}: {e}".encode())
        os._exit(1)
    os.close(w)
    return "child"
