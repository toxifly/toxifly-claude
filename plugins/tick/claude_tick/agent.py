"""Which coding agent runs this session (Claude Code or Codex CLI), its session id, its
transcript, and how a finished tick reaches it.

Claude Code runs `tick run` as a background command and starts a turn when it exits.
Codex CLI has no such wake: its shell tool ends the commands a turn started (a process that
leaves its session survives), and an idle session takes a new turn only from a message queued
into it with `codex queue --thread <id> --message <text>` (a message queued during a turn
waits for that turn to end). So in Codex, `tick run` detaches itself and queues its line.
"""
import glob
import json
import os
import re
import subprocess
from pathlib import Path

CLAUDE, CODEX = "claude", "codex"


def tool():
    """Codex sets CODEX_THREAD_ID in every command it runs. It wins over Claude's variable,
    which a Codex session started from a Claude Code shell inherits."""
    if os.environ.get("TICK_TOOL") in (CLAUDE, CODEX):
        return os.environ["TICK_TOOL"]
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


def queue(session, line):
    """Queue the tick's line into the Codex session; True when Codex accepted it."""
    try:
        p = subprocess.run([codex_bin(), "queue", "--thread", session,
                            "--message", f"tick: {line}\n{WAKE_NOTE}"],
                           capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"codex queue failed: {e}", flush=True)
        return False
    if p.returncode != 0:
        print(f"codex queue failed ({p.returncode}): {p.stderr.strip()[-500:]}", flush=True)
    return p.returncode == 0


def size(path):
    try:
        return os.path.getsize(path) if path else None
    except OSError:
        return None


def detach(log):
    """Fork into a new session with stdio on `log`; True in the detached child. The parent
    returns once the child has left the caller's session, so Codex's end-of-command cleanup
    can't reach it."""
    pid = os.fork()
    if pid:
        os.waitpid(pid, 0)
        return False
    os.setsid()
    if os.fork():
        os._exit(0)
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    return True
