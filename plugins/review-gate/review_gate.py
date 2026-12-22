#!/usr/bin/env python3
"""review-gate: hold an agent's `git push` until the code added since the last review is reviewed.

  review-gate hook [claude|codex]   PreToolUse/PostToolUse hook for Bash (hook JSON on stdin)
  review-gate plan [--by codex]     what a push from this repo needs now, and why
  review-gate mark --by claude|codex
                                    record HEAD as reviewed by that tool (after the fixes);
                                    refused on a detached HEAD, and on the default branch
                                    unless --on-default-branch says it is meant
  review-gate reviews [base]        each review since base: who did it, the commits it covered
  review-gate cross-review [base]   an independent, report-only review of the commits since
                                    base that no Claude review or cross-review covered: by
                                    Claude, or by a fresh Codex session where Claude isn't
                                    installed or signed in; nothing if there are none
  review-gate install-codex         add the gate's hooks to Codex's hooks.json (backed up)
  review-gate uninstall-codex       remove them again
  review-gate [command] --help      this text; nothing is run

An argument a command doesn't know is an error, and the command doesn't run.

The same code serves Claude Code and Codex CLI: both send the hook JSON with `tool_name`
"Bash" and the command in `tool_input.command`, and both take the same deny and
additionalContext replies. The tool is named on the hook's command line (Codex input also
carries a `turn_id`, which Claude's does not). Only the review steps the gate asks for differ.
Under Codex they use the newest model of the astra line in Codex's model list (else the
model set in Codex's config.toml) at medium effort; REVIEW_GATE_CODEX_MODEL overrides it.

A review is recorded as the commit-message trailer `Review-gate: reviewed`, with
`Review-gate-by: claude|codex` naming the tool (a review without one predates Codex
support and was Claude's), so it travels with the branch across clones, machines and
rebases. A review covers the commits since the previous review, or, with the trailer
`Review-gate-covers: <commit>` that cross-review writes, every commit since that one. New code = non-merge commits reachable
from HEAD but not from the newest reviewed commit, nor from a remote branch other than this
branch's own upstream (those went through their own flow). With no reviewed commit yet,
everything already pushed is the baseline. When a command commits before it pushes, its
uncommitted changes count too; if that commit ends a merge, only the lines that differ from
every parent do, and the merged commits count like any others. Scripts run from a file (`./ship.sh`) are not
read, so a push inside one passes unchecked. Files marked `linguist-generated` or
`linguist-documentation` in .gitattributes are never reviewed.

Per-repo overrides: `.review-gate.toml` at the repo root (min_lines, skip, sensitive; the
lists add to the defaults). Globs match the path with a leading "/", and `*` crosses
directories, e.g. "*/crates/ffi*".
"""
import argparse
import contextlib
import functools
import fnmatch
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

try:
    import tomllib
except ImportError:  # Python < 3.11: the defaults still apply
    tomllib = None

DEFAULTS = {
    "min_lines": 30,
    "skip": ["*.md", "*.rst", "*/docs/*", "*/LICENSE*", "*.png", "*.jpg", "*.jpeg", "*.gif",
             "*.svg", "*.webp", "*.ico", "*.lock", "*/package-lock.json", "*/generated/*"],
    "sensitive": ["*/.github/*", "*/deploy/*", "*.sh", "*Dockerfile*", "*migration*", "*auth*",
                  "*secret*", "*security*", "*crypt*", "*/.claude/*", "*.service", "*hook*",
                  "*permission*", "*/.review-gate.toml"],
}
TRAILER = "Review-gate: reviewed"
BY, COVERS = "Review-gate-by", "Review-gate-covers"
TOOLS = ("claude", "codex")
CODEX_HOME = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
WRAPPER = Path.home() / ".local/bin/review-gate"  # install.sh: runs the installed plugin version
CROSS_TIMEOUT = int(os.environ.get("REVIEW_GATE_CROSS_TIMEOUT") or 3600)  # seconds
BYPASS = "REVIEW_GATE=skip"
NOTES = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "review-gate"
SEPARATOR_CHARS = set(";&|()\n")
# git subcommands that move the branch: a push after one in the same command would carry
# commits the hook can't see (`commit` is counted instead, see plan)
MOVERS = {"merge", "cherry-pick", "am", "rebase", "reset", "checkout", "switch", "pull", "revert",
          "update-ref", "branch"}
RESET_MODES = {"--hard", "--soft", "--mixed", "--keep", "--merge"}
NEW_BRANCH_OPTS = {"-b", "-B", "-c", "-C", "--orphan"}
# wrapper -> its options that take a value
WRAPPERS = {"env": {"-u", "-C", "-S", "--unset", "--chdir"}, "time": {"-f", "-o"},
            "nohup": set(), "command": set(), "exec": {"-a"}, "nice": {"-n"},
            "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U", "--chdir"},
            "timeout": {"-s", "-k", "--signal", "--kill-after"}, "stdbuf": {"-i", "-o", "-e"},
            "ionice": {"-c", "-n", "-p"}, "xargs": {"-a", "-d", "-E", "-I", "-L", "-n", "-P", "-s"}}
CHDIR_OPTS = {"env": {"-C", "--chdir"}, "sudo": {"-D", "--chdir"}}
SHELLS = {"bash", "sh", "zsh", "dash"}
KEYWORDS = {"if", "then", "else", "elif", "while", "until", "do", "!", "{"}
SHELL_SCRIPT_OPT = re.compile(r"-[A-Za-z]*c[A-Za-z]*")
GIT_ARG_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
VAR = re.compile(r"\$(?:\{(\w+)\}|(\w+))")
HUNK = re.compile(r"@@ -\S+ \+(\d+)(?:,(\d+))? @@")
HEREDOC = re.compile(r"(?<!<)<<(-?)[ \t]*(['\"]?)([A-Za-z_][\w.-]*)\2")


def git(repo, *args, check=True, stdin=None):
    """git's output, stripped, or with -z exactly as it is: a path can start with a space.
    Decoded by hand, as text mode would turn a carriage return inside a line into a new line."""
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                       input=stdin and stdin.encode("utf-8", "surrogateescape"))
    out, err = (b.decode("utf-8", "surrogateescape") for b in (p.stdout, p.stderr))
    if p.returncode:
        if check:
            raise RuntimeError(err.strip() or f"git {' '.join(args)} failed")
        return None
    return out if "-z" in args else out.strip()


def config(repo):
    """(settings, warning): a file that can't be used leaves the defaults on, with a warning."""
    cfg, path = dict(DEFAULTS), Path(repo) / ".review-gate.toml"
    if not path.exists():
        return cfg, None
    if tomllib is None:
        return cfg, f"{path.name} needs Python 3.11+ to be read; using the defaults"
    try:
        local = tomllib.loads(path.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        return cfg, f"{path.name} is unreadable ({e}); using the defaults"
    bad = [k for k, v in local.items() if not valid_setting(k, v)]
    if bad:
        return cfg, f"{path.name} has invalid {', '.join(bad)}; using the defaults"
    for k, v in local.items():
        cfg[k] = cfg[k] + v if isinstance(v, list) else v
    return cfg, None


def valid_setting(key, value):
    if key == "min_lines":
        return type(value) is int and value >= 0
    return key in ("skip", "sensitive") and isinstance(value, list) and \
        all(isinstance(g, str) for g in value)


def matches(path, globs):
    return any(fnmatch.fnmatch("/" + path, g) for g in globs)


def marked_by_attributes(repo, paths):
    out = git(repo, "check-attr", "-z", "--stdin", "linguist-generated", "linguist-documentation",
              stdin="\0".join(paths) + "\0").split("\0")
    return {out[i] for i in range(0, len(out) - 2, 3) if out[i + 2] in ("set", "true")}


def is_commit(repo, rev):
    return git(repo, "rev-parse", "-q", "--verify", f"{rev}^{{commit}}", check=False)


def empty_tree(repo):
    return git(repo, "hash-object", "-t", "tree", "/dev/null")


def code_lines(repo, lines, cfg):
    """{path: lines} that count as code: changed, not skipped by config or attributes."""
    code = {p: n for p, n in lines.items() if n and not matches(p, cfg["skip"])}
    for p in marked_by_attributes(repo, list(code)) if code else ():
        del code[p]
    return code


def plan(repo, committed=()):
    """Commits and per-file changed lines (summed over commits) the next push would carry
    unreviewed. If the repo's top level is in `committed`, the push comes after a
    `git commit` in the same command, so the uncommitted changes (tracked and untracked)
    count too: at hook time they aren't committed yet. If that commit ends a merge, the push
    also carries the commits being merged."""
    repo = git(repo, "rev-parse", "--show-toplevel")
    pending = repo in committed
    upstream = git(repo, "rev-parse", "--abbrev-ref", "@{upstream}", check=False)
    others = ([f"--exclude={upstream}"] if upstream else []) + ["--exclude=*/HEAD", "--remotes"]
    born = is_commit(repo, "HEAD")  # a new repo's first commit may come in this command
    merging = merge_heads(repo) if pending else []
    tips = ["HEAD", *merging]
    reviewed = git(repo, "log", "--format=%H", f"--grep=^{TRAILER}$", *tips, "--not",
                   *others).split() if born else []
    revs = [*tips, "--not", *reviewed, *others] if reviewed else \
        [*tips, "--not", "--exclude=*/HEAD", "--remotes"]
    commits, lines, _ = changes(repo, revs) if born else ([], {}, {})
    rng = review_range(repo, commits) if born else f"{empty_tree(repo)}..HEAD"
    cfg, warning = config(repo)
    if pending:
        for path, n in uncommitted(repo, cfg, merging).items():
            lines[path] = lines.get(path, 0) + n
        commits = [["(uncommitted)"]] + commits
        if born and len(commits) == 1:
            rng = f"{git(repo, 'rev-parse', '--short=12', 'HEAD')}..HEAD"
    code = code_lines(repo, lines, cfg)
    return {"commits": commits, "code": code, "lines": sum(code.values()),
            "sensitive": sorted(p for p in code if matches(p, cfg["sensitive"])),
            "min_lines": cfg["min_lines"], "range": rng, "pending": pending,
            "since": "the last review" if reviewed else "what is already pushed",
            "warning": warning}


def merge_heads(repo):
    """The commits an unfinished merge is merging into HEAD; [] if there is none."""
    path = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD"))
    return path.read_text().split() if path.exists() else []


def hunks(repo, base):
    """{path: [[first new line, the line after the last, Counter of deleted lines]]}, in file
    order, of the tracked changes against base; None if git's list of paths and its patch
    can't be matched up."""
    diff = ["diff", "-z", "--no-ext-diff", "--no-textconv", "--no-color", "--submodule=short",
            "-M", "--diff-filter=u"]  # u: an unmerged path is listed a second time, as itself
    fields = iter(git(repo, *diff, "--name-status", base).split("\0"))
    paths = []  # one for each section of the patch
    for status in filter(None, fields):
        path = next(fields)
        if status[0] in "RC":
            path = next(fields)  # the new name
        # a changed type (a file that became a symlink) is a deletion and then a new file
        paths += [path] * (2 if status == "T" else 1)
    patch = git(repo, *diff, "-p", "-U0", "--inter-hunk-context=0", base)
    # every content line has a prefix, so only a file's header starts with "diff --git"
    sections = re.split(r"^diff --git ", patch, flags=re.M)[1:]
    if len(paths) != len(sections):
        return None
    found = {}
    for path, text in zip(paths, sections):
        mine, in_hunk = found.setdefault(path, []), False
        for line in text.split("\n"):
            m = HUNK.match(line)
            if m:
                n = int(m[2] or 1)
                start = int(m[1]) + (n == 0)  # a pure deletion names the line before it
                mine.append([start, start + n, Counter()])
                in_hunk = True
            elif in_hunk and line.startswith("-"):
                mine[-1][2][line] += 1
    return found


def common_lines(ours, theirs):
    """What each hunk in ours shares with the hunks in theirs that touch it: [(set of new
    lines, Counter of deleted lines)]. One walk over both sorted lists, as a large merge can
    have tens of thousands of hunks."""
    shared, i = [], 0
    for start, end, deleted in ours:
        while i < len(theirs) and theirs[i][1] < start:
            i += 1
        added, gone, k = set(), Counter(), i
        while k < len(theirs) and theirs[k][0] <= end:
            a, b, lines = theirs[k]
            added.update(range(max(a, start), min(b, end)))
            small, large = sorted((lines, deleted), key=len)
            for line in small:
                if line in large:
                    gone[line] += lines[line]
            k += 1
        shared.append((added, deleted & gone))
    return shared


def resolved(repo, parents, cfg):
    """{path: lines} of the tracked changes that differ from every parent of an unfinished
    merge: what the merge itself changes, not what it takes over from one side. Only code
    paths are looked at. None if a diff can't be read."""
    diffs = [hunks(repo, p) for p in parents]
    if None in diffs:
        return None
    first, *rest = diffs
    lines = {}
    for path in code_lines(repo, dict.fromkeys(set(first).intersection(*rest), 1), cfg):
        n = 0
        for each in zip(*(common_lines(first[path], other[path]) for other in rest)):
            added = set.intersection(*(a for a, _ in each))
            deleted = functools.reduce(lambda x, y: x & y, (d for _, d in each))
            n += len(added) + sum(deleted.values())
        lines[path] = n
    return lines


def uncommitted(repo, cfg, merging=()):
    """{path: changed lines} of tracked changes against HEAD (in an unfinished merge: against
    HEAD and each commit in `merging`) and of untracked files."""
    lines = resolved(repo, ["HEAD", *merging], cfg) if merging else None
    if lines is None:
        base, lines = "HEAD" if is_commit(repo, "HEAD") else empty_tree(repo), {}
        for entry in filter(None, git(repo, "diff", "--numstat", "--no-renames", "-z", base)
                            .split("\0")):
            added, deleted, path = entry.split("\t", 2)
            lines[path] = sum(int(n) for n in (added, deleted) if n.isdigit())
    for path in filter(None, git(repo, "ls-files", "-z", "--others", "--exclude-standard")
                         .split("\0")):
        with contextlib.suppress(OSError):
            with open(Path(repo) / path, "rb") as f:
                lines[path] = f.read(4 << 20).count(b"\n")
    return lines


def changes(repo, revs):
    """([[commit, parents…]] newest first, {path: lines} summed, {commit: {path: lines}})."""
    commits, lines, per_commit = [], {}, {}
    out = git(repo, "log", "-z", "--no-merges", "--topo-order", "--numstat", "-M",
              "--format=%x01%H %P", *revs)
    for chunk in out.split("\x01")[1:]:
        head, _, stats = chunk.partition("\0")
        commits.append(head.split())
        mine = per_commit.setdefault(commits[-1][0], {})
        fields = (e.lstrip("\n") for e in stats.split("\0"))
        for entry in filter(None, fields):
            added, deleted, path = entry.split("\t", 2)
            if not path:  # a moved file: its old and new paths follow, and only edits count
                next(fields, None)
                path = next(fields, "")
            n = sum(int(n) for n in (added, deleted) if n.isdigit())
            lines[path] = lines.get(path, 0) + n
            mine[path] = mine.get(path, 0) + n
    return commits, lines, per_commit


def review_range(repo, commits):
    """`<base>..HEAD`, from the oldest unreviewed commit's parent, or the empty tree when
    the history starts there."""
    if not commits:
        return "HEAD"
    if len(commits[-1]) > 1:
        return f"{commits[-1][1][:12]}..HEAD"
    return f"{empty_tree(repo)}..HEAD"


def decide(p, bypass=False, tool="claude"):
    """('clear' | 'skip' | 'note' | 'review', message)."""
    n, k = p["lines"], len(p["commits"])
    if not k:
        return "clear", ""
    if not n:
        return "skip", ""
    if bypass:
        return "note", (f"review-gate: pushed without review on request: {n} changed code lines "
                        f"in {k} commits since {p['since']}.")
    if n < p["min_lines"]:
        if not p["sensitive"]:
            return "skip", ""
        return "note", (f"review-gate: review skipped ({n} changed code lines, under "
                        f"{p['min_lines']}), but they touch {', '.join(p['sensitive'][:5])}. "
                        f"A review can still be asked for if the change is risky.")
    steps = codex_steps(p["range"]) if tool == "codex" else \
        "Run the review-gate skill, then push again."
    if p.get("pending"):
        steps = ("This command commits before it pushes, so its uncommitted changes count: "
                 "commit them in a command of their own first. " + steps)
    return "review", (f"review-gate: this push carries {n} changed code lines in {k} commits "
                      f"since {p['since']} ({p['range']}), unreviewed. {steps} If the user asked "
                      f"to push without review, prefix the push command with {BYPASS}.")


def codex_model():
    """REVIEW_GATE_CODEX_MODEL, else the newest astra model in Codex's model list, else the
    model in Codex's config.toml, else None (Codex's own default)."""
    if os.environ.get("REVIEW_GATE_CODEX_MODEL"):
        return os.environ["REVIEW_GATE_CODEX_MODEL"]
    with contextlib.suppress(OSError, ValueError, AttributeError, TypeError):
        models = json.loads((CODEX_HOME / "models_cache.json").read_text())
        models = models.get("models", []) if isinstance(models, dict) else models
        found = (re.fullmatch(r"gpt-(\d+(?:\.\d+)*)-astra", str(e.get("slug", ""))) for e in models)
        astra = [(tuple(int(x) for x in m[1].split(".")), m[0]) for m in found if m]
        if astra:
            return max(astra)[1]
    if tomllib:
        with contextlib.suppress(OSError, ValueError):
            model = tomllib.loads((CODEX_HOME / "config.toml").read_text()).get("model")
            if isinstance(model, str) and model:
                return model
    return None


def codex_opts(model):
    """Codex options for the model (if known) at medium effort."""
    return ([f"model={json.dumps(model)}"] if model else []) + ['model_reasoning_effort="medium"']


def codex_steps(rng):
    """The review a Codex session runs: simplify, then Codex's own review, both on the newest
    astra model at medium effort, then the tests and the mark."""
    base = rng.split("..")[0] if ".." in rng else "HEAD"
    opts = " ".join(f"-c {shlex.quote(o)}" for o in codex_opts(codex_model()))
    simplify = ("Simplify the changes in " + rng + ": reuse existing code, remove duplication "
                "and dead code, make it clearer and cheaper, with no change in behaviour. Edit "
                "the files; do not commit.")
    return (f"Review it with Codex, in the repo: (1) `codex exec {opts} --sandbox workspace-write "
            f"{shlex.quote(simplify)} </dev/null`, check its edits and commit them "
            f"(\"Review: simplify\"); (2) `codex review {opts} --base {base} </dev/null` (report "
            f"only), fix each real finding and commit (\"Review: fixes\"); (3) run the project's "
            f"tests and fix what breaks; (4) `review-gate mark --by codex` (with "
            f"`--on-default-branch` only if the reviewed commits really are on the default "
            f"branch), then push again. Tell the user what the review changed.")


def pushes(command, cwd, shell_vars=None, committed=None, events=None):
    """(directory, bypass) for each `git push` in a shell command, following `cd`, `git -C`,
    wrappers (`sudo`, `timeout`, …), variables, and scripts passed by `bash -c` or heredoc.
    Quoted text is data: `echo "git push"` is not a push. A directory that can't be resolved
    (`cd $(…)`) leaves the current one; a `cd` inside `( … )` ends with it. The directory of
    each `git commit` goes into `committed`, if given, and `events` (if given) gets, in order,
    ("move", directory, subcommand) for each git command that moves a branch (moves_branch)
    and ("push", directory, bypass) for each push."""
    lex = shlex.shlex(inline_heredocs(command.replace("\\\n", " ")), posix=True,
                      punctuation_chars="();<>|&\n")
    lex.whitespace, lex.whitespace_split = " \t\r", True
    try:
        tokens = list(lex)
    except ValueError:
        return []
    found, where, svars, words, subshells = [], Path(cwd), dict(shell_vars or {}), [], []

    def moved(path):
        s = VAR.sub(lambda m: svars.get(m[1] or m[2], os.environ.get(m[1] or m[2], m[0])), path)
        return where if "$" in s or "`" in s else where / os.path.expanduser(s)

    for tok in tokens + [";"]:
        if not set(tok) <= SEPARATOR_CHARS:
            words.append(tok)
            continue
        assigned, words, chdir = unwrap(words)
        where = moved(chdir) if chdir else where
        cmd, args, words = (os.path.basename(words[0]), words[1:], []) if words else ("", [], [])
        if cmd in ("", "export"):
            svars.update(a.split("=", 1) for a in assigned + args if ASSIGNMENT.match(a))
        elif cmd == "cd":
            where = moved(args[0]) if args else Path.home()
        elif cmd in SHELLS:
            i = next((i for i, a in enumerate(args[:-1]) if SHELL_SCRIPT_OPT.fullmatch(a)), None)
            if i is not None:
                found += pushes(args[i + 1], where, svars | dict(a.split("=", 1) for a in assigned),
                                committed, events)
        elif cmd == "git":
            repo, i = where, 0
            while i < len(args) and args[i].startswith("-"):
                if args[i] == "-C" and i + 1 < len(args):
                    repo = moved(args[i + 1])
                i += 2 if args[i] in GIT_ARG_OPTS else 1
            sub = args[i] if i < len(args) else ""
            if sub == "commit" and committed is not None:
                committed.add(repo)
            if events is not None and moves_branch(sub, args[i + 1:], repo):
                events.append(("move", repo, sub))
            if sub == "push":
                bypass = BYPASS in assigned or svars.get("REVIEW_GATE") == "skip"
                found.append((repo, bypass))
                if events is not None:
                    events.append(("push", repo, bypass))
        for ch in tok:
            if ch == "(":
                subshells.append((where, dict(svars)))
            elif ch == ")" and subshells:
                where, svars = subshells.pop()
    return found


def unwrap(words):
    """(assignments, the wrapped command's words, directory a wrapper changes to)."""
    assigned, chdir = [], None
    while words:
        if ASSIGNMENT.match(words[0]):
            assigned.append(words.pop(0))
            continue
        if words[0] in KEYWORDS:
            words.pop(0)
            continue
        name = os.path.basename(words[0])
        if name not in WRAPPERS:
            break
        words.pop(0)
        while words and words[0].startswith("-") and words[0] != "-":
            opt = words.pop(0)
            if opt == "--":
                break
            if opt in WRAPPERS[name] and words:
                value = words.pop(0)
                chdir = value if opt in CHDIR_OPTS.get(name, ()) else chdir
        if name == "timeout" and words:
            words.pop(0)
    return assigned, words, chdir


def inline_heredocs(command):
    """Turn each heredoc into a `-c '<body>'` argument: a shell reading one runs it as a
    script, any other command ignores it, and its text is never read as commands here."""
    lines, out, i = command.split("\n"), [], 0
    while i < len(lines):
        line, bodies = lines[i], []
        i += 1
        for m in HEREDOC.finditer(line):
            body = []
            while i < len(lines) and (lines[i].lstrip("\t") if m[1] else lines[i]) != m[3]:
                body.append(lines[i])
                i += 1
            i += 1
            bodies.append("-c " + shlex.quote("\n".join(body)))
        out.append(HEREDOC.sub(lambda _, it=iter(bodies): next(it), line))
    return "\n".join(out)


def hook(tool=None):
    """PreToolUse: deny an unreviewed push (the reason goes to Claude), or save its notes.
    PostToolUse: give the saved notes to Claude to tell the user, so a push that fails says
    nothing (PreToolUse context reaches Claude only with an allow, which would skip the
    permission check). The gate's own failures never block a command."""
    try:
        data = json.load(sys.stdin)
        event, key = data.get("hook_event_name"), str(data.get("tool_use_id") or "")
        tool = tool or ("codex" if "turn_id" in data else "claude")
    except Exception as e:
        print(json.dumps({"systemMessage": f"review-gate failed, push not checked: {e!r}"}))
        return
    saved = NOTES / f"{key}.txt" if re.fullmatch(r"[\w-]+", key) else None
    if event == "PostToolUse":
        if saved and saved.exists():
            print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext":
                  f"Pass this on to the user in your reply: {saved.read_text()}"}}))
            saved.unlink()
        return
    deny, notes = check(data, tool)
    if deny:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                 "permissionDecision": "deny",
                                                 "permissionDecisionReason": deny}}))
    elif notes and not (saved and save_note(saved, " ".join(notes))):
        print(json.dumps({"systemMessage": " ".join(notes)}))


def save_note(path, text):
    """Keep a note for the PostToolUse hook; False if it can't be kept."""
    try:
        NOTES.mkdir(parents=True, exist_ok=True)
        for old in NOTES.glob("*.txt"):
            with contextlib.suppress(FileNotFoundError):  # another session's hook took it
                if time.time() - old.stat().st_mtime > 86400:  # its push failed
                    old.unlink()
        path.write_text(text)
        return True
    except OSError:
        return False


@functools.lru_cache(maxsize=None)
def toplevel(repo):
    return git(repo, "rev-parse", "--show-toplevel", check=False)


def moves_branch(sub, args, repo):
    """Whether `git <sub> <args>` can move a branch. Conservative: a form it can't tell from
    the words counts as a move, except the path forms of reset and checkout, a plain
    new-branch checkout or switch (it stays on the same commit), and a branch listing."""
    if sub not in MOVERS:
        return False
    plain = [a for a in args if not a.startswith("-")]
    if sub == "branch":
        return bool({"-f", "--force", "-m", "-M"} & set(args))
    if sub in ("reset", "checkout"):
        if RESET_MODES & set(args):
            return True
        if "--" in args:
            return False  # `<commit> -- <paths>` changes files, not HEAD
        if sub == "reset" and not plain:
            return False  # unstages everything; HEAD stays
        if plain and (Path(repo) / plain[0]).exists():
            return False  # a path, not a commit
    if sub in ("checkout", "switch") and NEW_BRANCH_OPTS & set(args) and len(plain) <= 1:
        return False
    return True


def moved_before_push(events):
    """The first subcommand in MOVERS that runs before a push in the same repo, or None. A
    push with the bypass is left to decide()."""
    moves = {}
    for kind, repo, extra in events:
        top = toplevel(repo)
        if kind == "move":
            moves.setdefault(top, extra)
        elif top and top in moves and not extra:
            return moves[top]
    return None


def check(data, tool="claude"):
    """(deny reason or None, notes) for the pushes in a Bash command."""
    try:
        command = data.get("tool_input", {}).get("command", "")
        committed, events = set(), []
        found = pushes(command, data.get("cwd") or os.getcwd(), committed=committed,
                       events=events) if "push" in command else []
        moved = moved_before_push(events)
    except Exception as e:
        return None, [f"review-gate failed, push not checked: {e!r}."]
    if moved:
        return (f"review-gate: this command runs `git {moved}` before `git push` in the same "
                "repo, so the push can carry commits the gate can't see yet. Run the push as a "
                "command of its own, after the rest has finished."), []
    notes, committed = [], {toplevel(r) for r in committed}
    for repo, bypass in dict.fromkeys(found):
        try:
            if not toplevel(repo):
                continue  # not a repo
            p = plan(repo, committed)
        except Exception as e:
            notes.append(f"review-gate failed in {repo}, push not checked: {e!r}.")
            continue
        if p["warning"]:
            notes.append(f"review-gate: {p['warning']}.")
        kind, msg = decide(p, bypass, tool)
        if kind == "review":
            return msg, notes
        if kind == "note":
            notes.append(msg)
    return None, notes


def show(repo, tool="claude"):
    p = plan(repo)
    kind, msg = decide(p, tool=tool)
    print(f"since {p['since']}: {len(p['commits'])} commits, {p['lines']} changed code lines "
          f"(threshold {p['min_lines']}) -> {kind}")
    for path, n in sorted(p["code"].items(), key=lambda x: -x[1]):
        print(f"  {n:6d}  {path}{'  [sensitive]' if path in p['sensitive'] else ''}")
    if p["commits"]:
        print(f"range: {p['range']}")
    if p["warning"]:
        print(f"warning: {p['warning']}")
    if msg:
        print(msg)


def is_default_branch(repo, branch):
    """Whether branch is the remote's default one; where the clone doesn't know that, main
    and master are taken for it."""
    head = git(repo, "symbolic-ref", "-q", "refs/remotes/origin/HEAD", check=False)
    return branch == head.removeprefix("refs/remotes/origin/") if head else \
        branch in ("main", "master")


def mark(repo, by, on_default=False):
    """Add the trailers to HEAD if it is unpushed, else record them in an empty commit. Only
    on a branch, and on the default branch only with on_default: a shell left in another
    checkout would otherwise put a review there that never happened."""
    branch = git(repo, "symbolic-ref", "-q", "--short", "HEAD", check=False)
    if not branch:
        sys.exit(f"mark: HEAD is detached in {repo}, not on a branch; nothing marked. Run it in "
                 f"the checkout of the branch that was reviewed.")
    if not on_default and is_default_branch(repo, branch):
        sys.exit(f"mark: {repo} is on {branch}, the default branch; nothing marked. Run it in the "
                 f"checkout of the branch that was reviewed, or, if the reviewed commits are on "
                 f"{branch} itself, add --on-default-branch.")
    if git(repo, "status", "--porcelain", "--untracked-files=no"):
        sys.exit("uncommitted changes: commit the review fixes first")
    if git(repo, "log", "-1", "--format=%(trailers:key=Review-gate,valueonly)") == "reviewed":
        print("HEAD is already marked reviewed")
        return
    trailers = ["--trailer", TRAILER, "--trailer", f"{BY}: {by}"]
    pushed = git(repo, "branch", "-r", "--contains", "HEAD")
    if pushed:
        git(repo, "commit", "--allow-empty", "-q", "-m", "Review: no changes", *trailers)
    else:
        git(repo, "commit", "--amend", "--no-edit", "-q", *trailers)
    print(f"reviewed up to {git(repo, 'rev-parse', '--short=12', 'HEAD')}"
          f"{' (empty commit: HEAD was already pushed)' if pushed else ''}")


def base_commit(repo, base=None):
    """(base as named, the commit where HEAD left it). The default base is the remote's
    default branch."""
    if base is None:
        base = next((r for r in ("origin/HEAD", "origin/main", "origin/master")
                     if is_commit(repo, r)),
                    None)
        if base is None:
            raise RuntimeError("no origin/HEAD, origin/main or origin/master: name the base")
    found = git(repo, "merge-base", "HEAD", base, check=False)
    if not found:
        raise RuntimeError(f"{base} is not a commit that shares history with HEAD")
    return base, found


def review_log(repo, base):
    """The reviews since base, oldest first: {commit, by, covers, covered: [commits]}."""
    fmt = (f"%H%x1f%(trailers:key={BY},valueonly,separator=%x2c)"
           f"%x1f%(trailers:key={COVERS},valueonly,separator=%x2c)")
    out = git(repo, "log", "-z", "--reverse", "--topo-order", f"--grep=^{TRAILER}$",
              f"--format={fmt}", f"{base}..HEAD")
    reviews = []
    for rec in filter(None, out.split("\0")):
        sha, by, covers = (rec.strip("\n").split("\x1f") + ["", ""])[:3]
        reviews.append({"commit": sha, "by": by.split(",")[0].strip() or "claude",
                        "covers": covers.split(",")[0].strip() or None})
    for r in reviews:
        if r["covers"] and is_commit(repo, r["covers"]):
            stop = [r["covers"]]
        elif r["covers"]:  # its base is gone (a rebase): count it as covering since base
            stop = [base]
        else:
            below = set(git(repo, "rev-list", r["commit"], "--not", base).split())
            stop = [base] + [o["commit"] for o in reviews
                             if o is not r and o["commit"] in below]
        r["covered"] = git(repo, "rev-list", "--no-merges", r["commit"], "--not", *stop).split()
    return reviews


def cross_todo(repo, base):
    """(reviews, commits since base that change code and no Claude review or cross-review
    covered, oldest first)."""
    reviews = review_log(repo, base)
    done = {c for r in reviews if r["by"] == "claude" or r["covers"] for c in r["covered"]}
    commits, lines, per_commit = changes(repo, ["HEAD", "--not", base])
    cfg, _ = config(repo)
    code = code_lines(repo, lines, cfg)
    todo = [c[0] for c in reversed(commits)
            if c[0] not in done and any(p in code for p in per_commit.get(c[0], {}))]
    return reviews, todo


def reviews(base=None):
    repo = git(Path.cwd(), "rev-parse", "--show-toplevel")
    base, found = base_commit(repo, base)
    log, todo = cross_todo(repo, found)
    print(f"reviews since {base} ({found[:12]}):" if log else f"no reviews since {base}")
    for r in log:
        kind = f"cross-review of everything since {r['covers'][:12]}" if r["covers"] else "review"
        print(f"  {r['commit'][:12]}  {r['by']} {kind}: {len(r['covered'])} commits "
              f"({' '.join(c[:12] for c in reversed(r['covered']))})")
    print(f"commits with code that no Claude review or cross-review covered: "
          f"{' '.join(c[:12] for c in todo) or 'none'}")


def tool_cmd(name):
    """The command that runs Claude or Codex (REVIEW_GATE_CLAUDE / REVIEW_GATE_CODEX)."""
    return shlex.split(os.environ.get(f"REVIEW_GATE_{name.upper()}") or name)


def claude_ready():
    """Claude Code is installed and signed in."""
    cmd = tool_cmd("claude")
    if not shutil.which(cmd[0]):
        return False
    try:
        p = subprocess.run([*cmd, "auth", "status", "--json"], capture_output=True, text=True,
                           timeout=60, stdin=subprocess.DEVNULL)
        return p.returncode == 0 and json.loads(p.stdout).get("loggedIn") is True
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        return False


def run_review(tool, repo, prompt):
    """(report, None) or (None, why it failed)."""
    if tool == "claude":
        cmd = [*tool_cmd("claude"), "-p", "--model", "opus", "--effort", "medium",
               "--allowedTools", "Read,Grep,Glob,Bash(git show:*),Bash(git diff:*),Bash(git log:*)",
               "--disallowedTools", "Edit,Write,NotebookEdit"]  # variadic: prompt on stdin
        stdin = prompt
    else:
        opts = [a for o in codex_opts(codex_model()) for a in ("-c", o)]
        cmd = [*tool_cmd("codex"), "exec", "--ephemeral", "--sandbox", "read-only",
               "-C", str(repo), *opts, prompt]
        stdin = ""  # Codex waits for stdin to close
    if not shutil.which(cmd[0]):
        return None, f"{cmd[0]} is not installed"
    try:
        p = subprocess.run(cmd, cwd=repo, capture_output=True, text=True, timeout=CROSS_TIMEOUT,
                           input=stdin)
    except subprocess.TimeoutExpired:
        return None, f"no report within {CROSS_TIMEOUT} s (REVIEW_GATE_CROSS_TIMEOUT)"
    except OSError as e:
        return None, repr(e)
    if p.returncode or not p.stdout.strip():
        tail = (p.stderr.strip().splitlines() or ["no output"])[-1][:300]
        return None, f"exit {p.returncode}: {tail}"
    return p.stdout.strip(), None


def cross_review(base=None):
    """An independent, report-only review of the commits no Claude review or cross-review has
    covered. Claude does it (`claude -p`, Opus, medium effort); where Claude isn't installed,
    signed in or able to finish, a fresh Codex session does. The report is kept in the git
    directory, and an empty commit records the review."""
    repo = git(Path.cwd(), "rev-parse", "--show-toplevel")
    base, found = base_commit(repo, base)
    _, todo = cross_todo(repo, found)
    if not todo:
        print(f"cross-review: Claude already reviewed every commit with code since {base} "
              f"({found[:12]}); nothing to do.")
        return
    if git(repo, "status", "--porcelain", "--untracked-files=no"):
        sys.exit("cross-review: uncommitted changes; commit or stash them first")
    listed = " ".join(c[:12] for c in todo)
    prompt = (f"Review these commits of the git repository at {repo} for correctness bugs, "
              f"security problems and broken rules of the project's AGENTS.md or CLAUDE.md, if "
              f"any. Report only: do not edit any file, do not commit, do not push. Commits, "
              f"oldest first: {listed}. Read each with `git show <commit>`, and the code around "
              f"it as needed. For each finding give the file and line, what goes wrong and when, "
              f"a suggested fix, and how sure you are. End with the number of findings; if there "
              f"are none, say so.")
    notes, tool = [], "claude"
    if not claude_ready():
        notes.append("Claude is not installed or not signed in here, so a fresh Codex session "
                     "did the independent review instead.")
        tool = "codex"
    report, why = run_review(tool, repo, prompt)
    if report is None and tool == "claude":
        notes.append(f"Claude's review failed ({why}), so a fresh Codex session did it instead.")
        tool = "codex"
        report, why = run_review(tool, repo, prompt)
    if report is None:
        sys.exit(" ".join(["cross-review:", *notes, f"{tool} failed: {why}.", "Nothing recorded."]))
    head = git(repo, "rev-parse", "HEAD")
    out = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")) / \
        "review-gate" / f"cross-review-{head[:12]}-{tool}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(f"# Cross-review by {tool} (report only)\n\nBase: {base} ({found})\n"
                   f"Commits: {listed}\n{' '.join(notes)}\n\n{report}\n")
    body = f"Commits reviewed: {listed}\n" + "".join(f"\n{n}\n" for n in notes)
    git(repo, "commit", "--allow-empty", "-q", "-m", f"Review: cross-review by {tool} (report only)",
        "-m", body, "--trailer", TRAILER, "--trailer", f"{BY}: {tool}",
        "--trailer", f"{COVERS}: {found}")
    print(report)
    print(f"\ncross-review by {tool} of {len(todo)} commits ({listed}); report saved to {out}; "
          f"recorded in {git(repo, 'rev-parse', '--short=12', 'HEAD')}. It changed no code: "
          f"fix the real findings and commit.{' ' + ' '.join(notes) if notes else ''}")


def is_gate_hook(h):
    return isinstance(h, dict) and re.search(r"review-gate['\"]? hook", str(h.get("command", "")))


def write_hooks(path, cfg):
    """Write Codex's hooks.json, after copying the old file aside."""
    path = path.resolve()
    if path.exists():
        backup = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(path, backup)
        print(f"backed up {path} to {backup.name}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(cfg, indent=2) + "\n")
    os.replace(tmp, path)


def codex_hooks():
    path = CODEX_HOME / "hooks.json"
    try:
        cfg = json.loads(path.read_text()) if path.exists() else {}
    except (OSError, ValueError) as e:
        sys.exit(f"{path} is unreadable ({e}); not changed")
    if not isinstance(cfg, dict) or not isinstance(cfg.setdefault("hooks", {}), dict):
        sys.exit(f"{path} is not a hooks file; not changed")
    return path, cfg


def install_codex():
    """Append the gate's PreToolUse and PostToolUse hooks to Codex's hooks.json, after the
    hooks already there (whose trust Codex keys by position), or update them in place."""
    if not os.access(WRAPPER, os.X_OK):
        sys.exit(f"{WRAPPER} is missing: run the repository's install.sh first (it adds the "
                 f"command that runs the plugin version Claude Code has installed)")
    path, cfg = codex_hooks()
    command = f"{shlex.quote(str(WRAPPER))} hook codex"
    changed = False
    for event in ("PreToolUse", "PostToolUse"):
        groups = cfg["hooks"].setdefault(event, [])
        ours = [h for g in groups for h in g.get("hooks", []) if is_gate_hook(h)]
        for h in ours:
            if h.get("command") != command:
                h["command"], changed = command, True
        if not ours:
            groups.append({"matcher": "Bash", "hooks": [
                {"type": "command", "command": command, "timeout": 15}]})
            changed = True
    if not changed:
        print(f"review-gate's hooks are already in {path}")
        return
    write_hooks(path, cfg)
    print(f"added review-gate's hooks to {path}. Codex runs a new hook only once it is trusted: "
          f"start Codex, open /hooks and trust the two review-gate hooks.")


def uninstall_codex():
    path, cfg = codex_hooks()
    changed = False
    for event, groups in list(cfg["hooks"].items()):
        for g in list(groups):
            kept = [h for h in g.get("hooks", []) if not is_gate_hook(h)]
            if len(kept) != len(g.get("hooks", [])):
                changed = True
                g["hooks"] = kept
                if not kept:
                    groups.remove(g)
        if changed and not groups:
            del cfg["hooks"][event]
    if not changed:
        print(f"no review-gate hooks in {path}")
        return
    write_hooks(path, cfg)
    print(f"removed review-gate's hooks from {path}")


class Parser(argparse.ArgumentParser):
    """--help prints the module's text; an error exits with 1, as 2 from a hook would block
    the command it checks."""
    def __init__(self, **kw):
        super().__init__(allow_abbrev=False, **kw)

    def format_help(self):
        return __doc__

    def error(self, message):
        sys.exit(f"{self.prog}: {message}; nothing was run (review-gate --help prints the usage)")


def parse(argv):
    parser = Parser(prog="review-gate")
    commands = parser.add_subparsers(dest="cmd", required=True)
    commands.add_parser("hook").add_argument("tool", nargs="?", choices=TOOLS)
    commands.add_parser("plan").add_argument("--by", choices=TOOLS, default="claude")
    marking = commands.add_parser("mark")
    marking.add_argument("--by", choices=TOOLS, required=True)
    marking.add_argument("--on-default-branch", action="store_true")
    for name in ("reviews", "cross-review"):
        commands.add_parser(name).add_argument("base", nargs="?")
    for name in ("install-codex", "uninstall-codex"):
        commands.add_parser(name)
    return parser.parse_args(argv or ["plan"])


def main():
    args = parse(sys.argv[1:])
    try:
        if args.cmd == "hook":
            hook(args.tool)
        elif args.cmd == "plan":
            show(Path.cwd(), args.by)
        elif args.cmd == "mark":
            mark(Path.cwd(), args.by, args.on_default_branch)
        elif args.cmd == "reviews":
            reviews(args.base)
        elif args.cmd == "cross-review":
            cross_review(args.base)
        elif args.cmd == "install-codex":
            install_codex()
        else:
            uninstall_codex()
    except RuntimeError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
