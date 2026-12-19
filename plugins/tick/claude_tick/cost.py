"""Keep the prompt cache warm, or let it go and wake cold?

All costs are in base-input-token units (1 = one uncached input token).
A cache write costs the tool's write ratio (Claude's 1-hour cache 2, Codex's default
30-minute cache on GPT-5.6 and later 1.25), output costs 5, a cache read costs the model's
read ratio. Subscription usage is assumed to scale the same way.
"""
import json
import math
import os
import statistics
from dataclasses import dataclass

from . import agent

CACHE_WRITE = {agent.CLAUDE: 2.0, agent.CODEX: 1.25}
OUTPUT = 5.0
CACHE_READ = {
    "claude-fable-5-2": 0.025,
    "claude-mythos-5-2": 0.025,
    "claude-fable-5-1": 0.025,
    "claude-mythos-5-1": 0.025,
    "claude-opus-5-5": 0.05,
    "claude-sonnet-5-5": 0.05,
    "gpt-6.3-astra": 0.05,
    "gpt-6.2-astra": 0.05,
    "gpt-6.2-sol": 0.05,
    "gpt-6.1-sol": 0.05,
    "gpt-6.1-terra": 0.05,
}
DEFAULT_CACHE_READ = 0.1
# Measured over this machine's transcripts (Dec 2026, 1,373 compactions): the first
# request after a compaction (system prompt, tools, summary, re-attached files)
# carries a median of 43k tokens below 150k before, 48k at 150-200k, ~80k above;
# the summary itself is a median of ~7k output tokens.
POST_COMPACT_BY_SIZE = ((150_000, 43_000), (200_000, 48_000))
DEFAULT_POST_COMPACT = 80_000
DEFAULT_SUMMARY_OUT = 7_000
# A quiet tick wake: ~2k new tokens written at 2x plus ~0.6k output at 5x.
DEFAULT_QUIET_WAKE = 7_000
DEFAULT_IDLE_COMPACT_MIN = 200_000


@dataclass
class Session:
    context: int
    model: str
    post_compact: int
    summary_out: int
    tool: str = agent.CLAUDE


def _usage_total(u):
    return (u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0)
            + u.get("cache_creation_input_tokens", 0))


def read_session(session_id, which=agent.CLAUDE):
    if which == agent.CODEX:
        return read_codex_session(session_id)
    path = agent.transcript_path(session_id, agent.CLAUDE)
    context, model = 0, ""
    post, summaries, pending = [], [], False
    if path:
        with open(path, errors="replace") as f:
            for line in f:
                if '"compactMetadata"' in line:
                    pending = True
                    continue
                if '"assistant"' not in line and "being continued" not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                m = d.get("message") or {}
                if d.get("type") == "user" and pending:
                    c = m.get("content")
                    text = c if isinstance(c, str) else " ".join(
                        x.get("text", "") for x in c or [] if isinstance(x, dict))
                    if "being continued" in text:
                        summaries.append(len(text) / 3.6)
                elif d.get("type") == "assistant":
                    total = _usage_total(m.get("usage") or {})
                    if total:
                        context, model = total, m.get("model", model)
                        if pending:
                            post.append(total)
                            pending = False
    return Session(
        context=context,
        model=model,
        post_compact=post_compact_estimate(context, post),
        summary_out=int(statistics.median(summaries)) if summaries else DEFAULT_SUMMARY_OUT,
    )


def read_codex_session(session_id):
    """Context size and model from a Codex rollout: the last request's input tokens (cached
    ones included) and the last turn's model. Codex compacts only when a turn fills the
    context, never while idle, so the compaction fields keep their defaults."""
    context, model = 0, ""
    path = agent.transcript_path(session_id, agent.CODEX)
    if path:
        with open(path, errors="replace") as f:
            for line in f:
                if '"token_count"' not in line and '"turn_context"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                p = rec.get("payload") or {}
                if rec.get("type") == "event_msg" and p.get("type") == "token_count":
                    last = (p.get("info") or {}).get("last_token_usage") or {}
                    context = last.get("input_tokens") or context
                elif rec.get("type") == "turn_context" and "model" in p:
                    model = p["model"]
    return Session(context=context, model=model, post_compact=DEFAULT_POST_COMPACT,
                   summary_out=DEFAULT_SUMMARY_OUT, tool=agent.CODEX)


def post_compact_estimate(context, measured):
    """Small contexts compact small; the session's own history counts only at full size."""
    for below, size in POST_COMPACT_BY_SIZE:
        if context < below:
            return size
    return int(statistics.median(measured)) if measured else DEFAULT_POST_COMPACT


def idle_compaction_threshold(which=agent.CLAUDE):
    """Token threshold for Claude Code's idle compaction, or None when it is off. Codex
    has no idle compaction."""
    if which == agent.CODEX:
        return None
    try:
        with open(os.path.expanduser("~/.claude/settings.json")) as f:
            settings = json.load(f)
    except (OSError, ValueError):
        settings = {}
    if settings.get("idleCompaction") is False or settings.get("autoCompactEnabled") is False:
        return None
    raw = os.environ.get("CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS") or (
        settings.get("env") or {}).get("CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS")
    try:
        return int(raw) if raw else DEFAULT_IDLE_COMPACT_MIN
    except ValueError:
        return DEFAULT_IDLE_COMPACT_MIN


@dataclass
class Plan:
    keep_warm: bool
    wakes: int
    warm_cost: float
    cold_cost: float
    cold_kind: str

    def summary(self):
        verdict = "keep-warm" if self.keep_warm else "sleep"
        sign = "<=" if self.keep_warm else ">"
        return (f"{verdict}: {self.wakes} wakes {self.warm_cost / 1000:.0f}k "
                f"{sign} {self.cold_kind} {self.cold_cost / 1000:.0f}k")


def plan(session, wait_s, keep_warm_s, quiet_wake=DEFAULT_QUIET_WAKE,
         idle_threshold=DEFAULT_IDLE_COMPACT_MIN, bias=1.0):
    """Decide for a quiet wait of wait_s seconds until the next expected event.

    Keeping warm costs one cached read of the context plus a quiet reply per wake.
    Letting it go costs either an idle compaction (summary, then a cold wake on the
    compacted context) or, below the idle-compaction threshold, a cold rewrite of
    the whole context. bias > 1 favours keeping warm (compaction loses detail).
    """
    r = CACHE_READ.get(session.model, DEFAULT_CACHE_READ)
    w = CACHE_WRITE[session.tool]
    c = session.context
    wakes = max(0, math.ceil(wait_s / keep_warm_s) - 1)
    if not c:
        return Plan(keep_warm=True, wakes=wakes, warm_cost=0, cold_cost=0, cold_kind="no transcript")
    warm = wakes * (r * c + quiet_wake)
    if idle_threshold is not None and c >= idle_threshold:
        cold = r * c + OUTPUT * session.summary_out + w * session.post_compact
        kind = "compact"
    else:
        cold = w * c
        kind = "cold"
    return Plan(keep_warm=warm <= cold * bias, wakes=wakes, warm_cost=warm,
                cold_cost=cold, cold_kind=kind)
