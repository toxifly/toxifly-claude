"""Run: python3 plugins/review-gate/tests/test_review_gate.py  (scratch git repos only, ~2 s)."""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import review_gate as rg  # noqa: E402

TMP = Path(tempfile.mkdtemp())


def sh(cwd, *cmd):
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def repo(name):
    """A clone of a fresh bare remote, with one pushed commit on main."""
    sh(TMP, "git", "init", "-q", "--bare", f"{name}.git")
    sh(TMP, "git", "clone", "-q", f"{name}.git", name)
    work = TMP / name
    sh(work, "git", "symbolic-ref", "HEAD", "refs/heads/main")
    for k, v in (("user.name", "t"), ("user.email", "t@t")):
        sh(work, "git", "config", k, v)
    commit(work, "README.md", "# r\n")
    sh(work, "git", "push", "-q", "-u", "origin", "HEAD:main")
    return work


def commit(work, path, text, msg="change"):
    f = work / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    sh(work, "git", "add", path)
    sh(work, "git", "commit", "-q", "-m", msg)


def mark(work, tool):
    rg.mark(work, tool, on_default=True)  # most scratch repos work on main


def code(n, tag="x"):
    return "".join(f"{tag}{i} = {i}\n" for i in range(n))


def hook(work, command, event="PreToolUse", key="toolu_1", args=(), **extra):
    data = {"cwd": str(work), "hook_event_name": event, "tool_use_id": key,
            "tool_input": {"command": command}, **extra}
    out = subprocess.run([sys.executable, str(ROOT / "review_gate.py"), "hook", *args],
                         input=json.dumps(data), capture_output=True, text=True, check=True,
                         env={**os.environ, "XDG_STATE_HOME": str(TMP / "state")}).stdout
    return json.loads(out) if out.strip() else None


def context(work, command):
    """What Claude is told after the push: the Pre hook saves it, the Post hook hands it over."""
    assert hook(work, command) is None
    out = hook(work, command, "PostToolUse")
    assert hook(work, command, "PostToolUse") is None  # handed over once
    return out and out["hookSpecificOutput"]["additionalContext"]


def test_decisions_by_size_kind_and_sensitivity():
    w = repo("sizes")
    assert rg.decide(rg.plan(w))[0] == "clear"
    commit(w, "docs/guide.md", "words\n" * 500)
    assert rg.decide(rg.plan(w))[0] == "skip"
    commit(w, "util.py", code(10))
    assert rg.decide(rg.plan(w))[0] == "skip"
    commit(w, "deploy/run.sh", "echo hi\n")
    kind, msg = rg.decide(rg.plan(w))
    assert kind == "note" and "deploy/run.sh" in msg, msg
    commit(w, "app.py", code(40))
    kind, msg = rg.decide(rg.plan(w))
    assert kind == "review" and "51 changed code lines in 4 commits" in msg, msg
    assert rg.decide(rg.plan(w), bypass=True)[0] == "note"


def test_mark_amends_unpushed_head_and_the_next_range_starts_after_it():
    w = repo("mark")
    commit(w, "app.py", code(40))
    mark(w, "claude")
    assert rg.TRAILER in sh(w, "git", "log", "-1", "--format=%B")
    assert sh(w, "git", "rev-list", "--count", "HEAD") == "2"  # amended, no extra commit
    assert rg.decide(rg.plan(w))[0] == "clear"
    commit(w, "more.py", code(35, "y"))
    p = rg.plan(w)
    assert p["lines"] == 35 and p["since"] == "the last review", p


def test_mark_on_a_pushed_head_adds_an_empty_commit():
    w = repo("pushed")
    commit(w, "app.py", code(40))
    sh(w, "git", "push", "-q")
    mark(w, "claude")
    assert sh(w, "git", "log", "-1", "--format=%s") == "Review: no changes"


def test_upstream_code_pushed_without_review_stays_in_the_next_review():
    w = repo("bypass")
    commit(w, "a.py", code(40))
    mark(w, "claude")
    sh(w, "git", "push", "-q")
    commit(w, "b.py", code(40, "b"))
    sh(w, "git", "push", "-q")  # e.g. REVIEW_GATE=skip, or pushed by hand
    commit(w, "c.py", code(5, "c"))
    assert rg.plan(w)["lines"] == 45


def test_other_remote_branches_are_the_baseline():
    w = repo("branches")
    sh(w, "git", "checkout", "-q", "-b", "develop")
    commit(w, "merged.py", code(200, "m"))
    sh(w, "git", "push", "-q", "-u", "origin", "develop")
    sh(w, "git", "checkout", "-q", "-b", "feature")
    commit(w, "feature.py", code(40, "f"))
    p = rg.plan(w)
    assert p["lines"] == 40 and list(p["code"]) == ["feature.py"], p


def test_push_detection():
    cases = {"git push": [("/c", False)], "cd /r && make && git push": [("/r", False)],
             "git -C /r push -q": [("/r", False)], 'echo "git push"': [],
             "cd a; cd b && git status && git push": [("/c/a/b", False)], "git pushx": [],
             "REVIEW_GATE=skip git push origin x": [("/c", True)],
             "git -c core.x=1 --no-pager push": [("/c", False)],
             'cd "/my dir" && git push': [("/my dir", False)],
             "bash -c 'cd /r && git push'": [("/r", False)],
             "cd /r\ngit push": [("/r", False)], "ls | grep push": [],
             "make &&\ngit push": [("/c", False)], "(cd /r);\ngit push": [("/c", False)],
             "make \\\n  && git push": [("/c", False)],
             "sudo -u bot git push": [("/c", False)], "timeout 60 git push": [("/c", False)],
             "nice -n 5 env -C /r git push": [("/r", False)],
             "bash -lc 'cd /r && git push'": [("/r", False)],
             "D=/r; cd $D && git push": [("/r", False)], "cd ${HOME}/r && git push":
                 [(f"{Path.home()}/r", False)], "cd $(git rev-parse --show-toplevel) && git push":
                 [("/c", False)], "export REVIEW_GATE=skip; git push": [("/c", True)],
             "cat > ship.sh <<'EOF'\ngit push\nEOF\nchmod +x ship.sh": [],
             "cd /r && bash <<EOF\ngit push\nEOF": [("/r", False)], "cat <<<push": [],
             "for r in a b; do git -C /r push; done": [("/r", False)],
             "if git push; then echo ok; fi": [("/c", False)]}
    for command, want in cases.items():
        got = [(str(d), b) for d, b in rg.pushes(command, "/c")]
        assert got == want, (command, got)


def test_hook_denies_unreviewed_pushes_and_hands_notes_to_claude_after_the_push():
    w = repo("hook")
    commit(w, "app.py", code(40))
    out = hook(w, "git push")["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "review-gate skill" in out["permissionDecisionReason"]
    assert "without review on request" in context(w, "REVIEW_GATE=skip git push")
    assert context(w, "ls") is None and context(TMP, "git push") is None  # not a push; not a repo
    out = hook(w, "REVIEW_GATE=skip git push", key="")
    assert "without review on request" in out["systemMessage"]  # no id to hand it over by
    out = subprocess.run([sys.executable, str(ROOT / "review_gate.py"), "hook"], input="nonsense",
                         capture_output=True, text=True)
    assert out.returncode == 0 and "review-gate failed" in out.stdout, out


def test_every_reviewed_branch_is_excluded_after_a_merge():
    w = repo("merge")
    sh(w, "git", "checkout", "-q", "-b", "a")
    commit(w, "a.py", code(40, "a"))
    mark(w, "claude")
    sh(w, "git", "checkout", "-q", "-b", "b", "HEAD~1")
    commit(w, "b.py", code(40, "b"))
    mark(w, "claude")
    sh(w, "git", "merge", "-q", "--no-edit", "a")
    assert rg.decide(rg.plan(w))[0] == "clear"


def test_subdirectory_unicode_names_and_a_repo_without_remotes():
    w = TMP / "local"
    sh(TMP, "git", "init", "-q", "local")
    for k, v in (("user.name", "t"), ("user.email", "t@t")):
        sh(w, "git", "config", k, v)
    commit(w, ".review-gate.toml", 'skip = ["*/vendor/*"]\n')
    commit(w, "vendor/é.py", code(100))
    commit(w, "src/é.py", code(40))
    p = rg.plan(w / "src")
    assert sorted(p["code"]) == [".review-gate.toml", "src/é.py"] and p["range"].startswith(
        sh(w, "git", "hash-object", "-t", "tree", "/dev/null")), p
    assert sh(w, "git", "diff", "--stat", p["range"])


def test_a_moved_file_counts_only_its_edits():
    w = repo("moves")
    commit(w, "old dir/app.py", code(100))
    mark(w, "claude")
    sh(w, "git", "mv", "old dir", "new dir")
    (w / "new dir/app.py").write_text(code(100) + "extra = 1\n")
    sh(w, "git", "commit", "-qam", "move")
    p = rg.plan(w)
    assert p["code"] == {"new dir/app.py": 1}, p


def test_gitattributes_generated_files_are_not_reviewed():
    w = repo("attrs")
    commit(w, ".gitattributes", "schema/*.cs linguist-generated\n")
    commit(w, "schema/Types.cs", code(100))
    assert rg.decide(rg.plan(w))[0] == "skip"


def test_repo_config_extends_the_defaults():
    w = repo("config")
    commit(w, ".review-gate.toml", 'min_lines = 10\nsensitive = ["*/core/*"]\n')
    commit(w, "core/x.py", code(3))
    kind, msg = rg.decide(rg.plan(w))
    assert kind == "note" and "core/x.py" in msg and ".review-gate.toml" in msg, (kind, msg)


def test_an_unusable_config_keeps_the_defaults_and_says_so():
    w = repo("badcfg")
    commit(w, ".review-gate.toml", 'min_lines = "10"\nskip = "*.py"\n')
    commit(w, "app.py", code(40))
    p = rg.plan(w)
    assert p["min_lines"] == 30 and "min_lines, skip" in p["warning"], p
    commit(w, ".review-gate.toml", "min_lines = [\n")
    out = hook(w, "git push")
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "unreadable" in context(w, "REVIEW_GATE=skip git push")


def test_a_command_that_commits_and_then_pushes_counts_what_it_commits():
    """The hook runs before the command, so the commit isn't made yet when the push is read."""
    w = repo("commitpush")
    (w / "app.py").write_text(code(40))  # untracked: `git add -A` will take it
    for cwd, command in ((w, "git add -A && git commit -qm app && git push"),
                         (TMP, f"cd {w} && git commit -qam app\ngit push -u origin HEAD"),
                         (TMP, f"git -C {w} commit -m x && git -C {w}/. push")):
        reason = hook(cwd, command)["hookSpecificOutput"]["permissionDecisionReason"]
        assert "commits before it pushes" in reason and "40 changed code lines" in reason, command
    assert hook(w, "git push") is None  # a push alone carries no commits yet
    (w / "app.py").write_text(code(5))
    commit(w, "notes.md", "words\n" * 100)
    assert hook(w, "git add -A && git commit -qm s && git push") is None  # under the threshold


def merging(name, base, ours, theirs):
    """A repo on branch work, in an unfinished merge of an origin/main that moved on. The
    merged side also brings 100 lines in a file of its own."""
    w = repo(name)
    commit(w, "app.py", base)
    sh(w, "git", "push", "-q")
    sh(w, "git", "checkout", "-q", "-b", "work")
    commit(w, "app.py", ours)
    mark(w, "claude")
    sh(w, "git", "checkout", "-q", "main")
    commit(w, "app.py", theirs)
    commit(w, "main.py", code(100, "m"))
    sh(w, "git", "push", "-q")
    sh(w, "git", "checkout", "-q", "work")
    subprocess.run(["git", "merge", "-q", "--no-commit", "origin/main"], cwd=w, capture_output=True)
    assert (w / ".git/MERGE_HEAD").exists()
    return w


FINISH = "git add -A && git commit -qm merge && git push -u origin work"


def test_an_unfinished_merge_counts_only_what_differs_from_every_parent():
    base = code(60)
    # both sides changed the file, far apart: nothing in it is the merge's own
    w = merging("cleanmerge", base, "o = 1\n" * 40 + base, base + "t = 1\n" * 40)
    assert rg.plan(w, {str(w)})["lines"] == 0
    assert hook(w, FINISH) is None
    (w / "main.py").write_text(code(100, "m").replace("m7 = 7\n", "") + "own = 1\n" * 2)
    assert rg.plan(w, {str(w)})["code"] == {"main.py": 2}  # the deleted line is in one parent only
    (w / "app.py").write_text((w / "app.py").read_text().replace("x30 = 30\n", ""))
    assert rg.plan(w, {str(w)})["code"] == {"main.py": 2, "app.py": 1}  # this one is in both
    (w / "new.py").write_text(code(40, "n"))
    reason = hook(w, FINISH)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "43 changed code lines" in reason, reason


def test_an_unfinished_merge_counts_its_conflict_resolution():
    base = code(60)
    w = merging("conflict", base, base.replace("x5 = 5", "x5 = 'ours'"),
                base.replace("x5 = 5", "x5 = 'theirs'"))
    assert sh(w, "git", "ls-files", "-u")
    (w / "app.py").write_text(base.replace("x5 = 5\n", code(40, "r")))
    for _ in range(2):  # before and after the resolution is staged
        assert rg.plan(w, {str(w)})["code"] == {"app.py": 40}
        sh(w, "git", "add", "-A")
    (w / "app.py").write_text(base.replace("x5 = 5", "x5 = 'theirs'"))
    assert hook(w, FINISH) is None  # one side taken as it is


def test_an_unfinished_merge_follows_a_file_the_other_side_moved():
    w = repo("mergemove")
    commit(w, "old.py", code(60))
    sh(w, "git", "push", "-q")
    sh(w, "git", "checkout", "-q", "-b", "work")
    commit(w, "old.py", code(60) + "o = 1\n" * 40)
    mark(w, "claude")
    sh(w, "git", "checkout", "-q", "main")
    sh(w, "git", "mv", "old.py", "new name é.py")
    sh(w, "git", "commit", "-qm", "move")
    sh(w, "git", "push", "-q")
    sh(w, "git", "checkout", "-q", "work")
    sh(w, "git", "merge", "-q", "--no-commit", "origin/main")
    assert rg.plan(w, {str(w)})["lines"] == 0


def test_an_unfinished_merge_with_a_changed_file_type_still_counts_the_other_files():
    """A file that became a symlink has two sections in git's patch and one path in its list."""
    for side in ("theirs", "ours"):
        w = repo(f"mergetype-{side}")
        for name in ("AGENTS.md", "CLAUDE.md", "z.py"):
            commit(w, name, code(20, name[0]))
        sh(w, "git", "push", "-q")
        sh(w, "git", "checkout", "-q", "-b", "work")
        links, other = ("main", "work") if side == "theirs" else ("work", "main")
        sh(w, "git", "checkout", "-q", links)
        (w / "CLAUDE.md").unlink()
        (w / "CLAUDE.md").symlink_to("AGENTS.md")
        sh(w, "git", "commit", "-qam", "link")
        sh(w, "git", "checkout", "-q", other)
        commit(w, "b.py", code(3))
        sh(w, "git", "push", "-q", "origin", "main")
        sh(w, "git", "checkout", "-q", "work")
        sh(w, "git", "merge", "-q", "--no-commit", "origin/main")
        with open(w / "z.py", "a") as f:
            f.write(code(50, "new"))
        assert rg.plan(w, {str(w)})["code"].get("z.py") == 50, side
        out = hook(w, FINISH)
        assert out and "unreviewed" in out["hookSpecificOutput"]["permissionDecisionReason"], side


def test_an_unfinished_merge_whose_diff_cannot_be_read_counts_everything():
    w = merging("mergeodd", code(60), code(61), "t = 1\n" + code(60))
    real, rg.hunks = rg.hunks, lambda repo, base: None
    try:
        assert rg.plan(w, {str(w)})["code"]["main.py"] == 100
    finally:
        rg.hunks = real


def test_an_unfinished_merge_with_very_many_hunks_is_counted_in_time():
    n = 20000
    ours = [[4 * i + 1, 4 * i + 2, rg.Counter({"-a": 1})] for i in range(n)]
    whole = [[1, 4 * n + 1, rg.Counter({"-a": n, **{f"-{i}": 1 for i in range(n)}})]]
    t = time.time()
    for a, b, lines, deleted in ((ours, ours, n, n), (ours, whole, n, n), (whole, ours, n, n)):
        shared = rg.common_lines(a, b)
        assert sum(len(x) for x, _ in shared) == lines
        assert sum(sum(d.values()) for _, d in shared) == deleted
    assert time.time() - t < 3


def test_an_unfinished_merge_reads_odd_names_and_carriage_returns():
    w = merging("mergenames", code(60), code(61), "t = 1\n" + code(60))
    (w / " first.py").write_text(code(5))
    (w / "\"q\" é.py").write_text("a\rdiff --git x\r@@ -1 +1,50 @@\n" * 4)
    sh(w, "git", "add", "-A")
    assert rg.plan(w, {str(w)})["code"] == {" first.py": 5, "\"q\" é.py": 4}
    sh(w, "git", "commit", "-qm", "merge")
    (w / " first.py").write_text(code(7))
    assert rg.plan(w, {str(w)})["code"] == {" first.py": 2}  # outside a merge too


def test_a_failure_inside_a_repo_is_reported_and_a_push_outside_one_is_not():
    w = repo("broken")
    commit(w, "a.py", code(40))
    tree = sh(w, "git", "rev-parse", "HEAD^{tree}")
    (w / ".git/objects" / tree[:2] / tree[2:]).unlink()
    note = context(w, "git push")
    assert note and "push not checked" in note, note
    assert hook(TMP, "git push") is None and context(TMP, "git push") is None


def test_an_unfinished_merge_of_an_unpushed_branch_counts_its_unreviewed_commits():
    w = repo("mergelocal")
    sh(w, "git", "checkout", "-q", "-b", "side")
    commit(w, "side.py", code(40, "s"))
    sh(w, "git", "checkout", "-q", "-b", "work", "main")
    commit(w, "a.py", code(3))
    sh(w, "git", "merge", "-q", "--no-commit", "side")
    p = rg.plan(w, {str(w)})
    assert p["code"] == {"side.py": 40, "a.py": 3} and rg.decide(p)[0] == "review", p
    assert rg.plan(w)["code"] == {"a.py": 3}  # a push without the commit leaves the merge here


def test_a_finished_merge_adds_none_of_the_merged_lines():
    """Merge commits themselves are not counted, so neither is a resolution made in one."""
    base = code(60)
    w = merging("finished", base, base.replace("x5 = 5", "x5 = 'ours'"),
                base.replace("x5 = 5", "x5 = 'theirs'"))
    (w / "app.py").write_text(base.replace("x5 = 5\n", code(40, "r")))
    sh(w, "git", "add", "-A")
    sh(w, "git", "commit", "-qm", "merge")
    assert rg.decide(rg.plan(w))[0] == "clear"
    commit(w, "more.py", code(5))
    assert rg.plan(w)["code"] == {"more.py": 5}


def test_a_push_after_a_command_that_moves_the_branch_is_refused():
    """A merge, pull, … before the push moves HEAD after the hook has read it."""
    w = repo("movers")
    (w / "a.py").write_text("x\n")  # a path, for the path forms of reset and checkout
    for sub in ("merge feature", "cherry-pick abc", "am x.patch", "rebase main", "reset --hard x",
                "checkout other", "switch other", "pull", "revert HEAD", "update-ref r x",
                "branch -f main x", "checkout -b new origin/x"):
        for command in (f"git {sub} && git push", f"cd {w} && git {sub}; git -C . push origin HEAD",
                        f"bash -c 'git {sub} && git push'", f"git -c a=b {sub} && git push",
                        f"(git {sub}) && git push"):
            out = hook(w, command)
            reason = out and out["hookSpecificOutput"]["permissionDecisionReason"]
            assert reason and f"`git {sub.split()[0]}`" in reason and "of its own" in reason, command
    for command in ("git push", "git status && git log -1 && git diff && git fetch && git push",
                    "git push && git checkout main", "git -C /tmp merge x && git push",
                    "REVIEW_GATE=skip git pull && REVIEW_GATE=skip git push",
                    "(cd /tmp && git merge x) && git push", "git checkout -- a.py && git push",
                    "git reset -q a.py && git push", "git reset && git push",
                    "git checkout HEAD~1 -- a.py && git push", "git checkout -b new && git push",
                    "git switch -c new && git push -u origin new", "git branch -a && git push"):
        assert hook(w, command) is None, command

def test_the_first_commit_of_a_new_repo_is_counted_when_the_same_command_pushes_it():
    w = TMP / "unborn"
    subprocess.run(["git", "init", "-q", str(w)], check=True)
    (w / "app.py").write_text(code(40))
    reason = hook(w, "git add -A && git commit -qm init && git push")
    assert "40 changed code lines" in reason["hookSpecificOutput"]["permissionDecisionReason"]
    assert hook(w, "git push") is None  # nothing committed, nothing to carry


# Codex: the input as Codex CLI 0.178 sends it (tool_use_id "exec-…", plus turn_id and model)
CODEX = {"session_id": "s", "turn_id": "t", "model": "m", "permission_mode": "default",
         "tool_name": "Bash"}


def test_codex_input_gets_codex_review_steps_and_the_same_reply_format():
    w = repo("codexhook")
    commit(w, "app.py", code(40))
    for args in (["codex"], []):  # named on the command line, or known by its turn_id
        out = hook(w, "git push", key="exec-1a2b", args=args, **CODEX)["hookSpecificOutput"]
        reason = out["permissionDecisionReason"]
        assert out["permissionDecision"] == "deny" and out["hookEventName"] == "PreToolUse"
        assert "codex review" in reason and "--by codex" in reason and "medium" in reason
        assert "review-gate skill" not in reason
    claude = hook(w, "git push", args=["claude"])["hookSpecificOutput"]["permissionDecisionReason"]
    assert "review-gate skill" in claude and "codex" not in claude
    assert hook(w, "REVIEW_GATE=skip git push", key="exec-9", args=["codex"], **CODEX) is None
    out = hook(w, "REVIEW_GATE=skip git push", "PostToolUse", key="exec-9", args=["codex"],
               tool_response="ok", **CODEX)["hookSpecificOutput"]
    assert out["hookEventName"] == "PostToolUse" and "without review" in out["additionalContext"]


def test_codex_model_is_the_newest_astra_else_the_configured_one_and_never_pinned():
    home, saved = TMP / "codexmodel", rg.CODEX_HOME
    home.mkdir()
    rg.CODEX_HOME = home
    try:
        assert rg.codex_model() is None and rg.codex_opts(None) == ['model_reasoning_effort="medium"']
        (home / "config.toml").write_text('model = "my-model"\n')
        assert rg.codex_model() == "my-model"
        (home / "models_cache.json").write_text(json.dumps([{"slug": s} for s in (
            "gpt-6.2-astra", "gpt-6.10-astra", "gpt-7-sol", "gpt-6-astra", "codex-auto-review")]))
        assert rg.codex_model() == "gpt-6.10-astra"
        assert rg.codex_opts("gpt-6.10-astra")[0] == 'model="gpt-6.10-astra"'
        assert "-c 'model=\"gpt-6.10-astra\"'" in rg.codex_steps("abc..HEAD")
        assert "--base abc " in rg.codex_steps("abc..HEAD")
        os.environ["REVIEW_GATE_CODEX_MODEL"] = "override"
        assert rg.codex_model() == "override"
    finally:
        os.environ.pop("REVIEW_GATE_CODEX_MODEL", None)
        rg.CODEX_HOME = saved


def run(work, *args, **env):
    return subprocess.run([sys.executable, str(ROOT / "review_gate.py"), *args], cwd=work,
                          capture_output=True, text=True, env={**os.environ, **env})


def by(work, rev="HEAD"):
    return sh(work, "git", "log", "-1", "--format=%(trailers:key=Review-gate-by,valueonly)", rev)


def test_mark_records_which_tool_reviewed_and_asks_when_not_told():
    w = repo("markby")
    commit(w, "a.py", code(40))
    assert run(w, "mark").returncode and "--by" in run(w, "mark").stderr
    assert run(w, "mark", "--by", "gpt").returncode
    assert run(w, "mark", "--by", "codex", "--on-default-branch").returncode == 0 and by(w) == "codex"
    assert rg.decide(rg.plan(w))[0] == "clear"


def refs(work):
    return sh(work, "git", "for-each-ref"), sh(work, "git", "rev-parse", "HEAD")


def test_help_and_unknown_arguments_run_nothing():
    """`mark … --help` in a checkout of the pushed default branch once added a review there."""
    w = repo("help")
    before = refs(w)
    for command in ("", "hook", "plan", "mark", "mark --by claude", "mark --by claude --bogus",
                    "mark --by claude --on-default-branch", "reviews", "cross-review",
                    "install-codex", "uninstall-codex"):
        for flag in ("--help", "-h"):
            out = run(w, *command.split(), flag, CODEX_HOME=str(TMP / "no-codex"))
            assert out.returncode == 0 and out.stdout.startswith("review-gate: hold"), command
            assert refs(w) == before, command
    sh(w, "git", "checkout", "-q", "-b", "work")  # where mark itself would run
    before = refs(w)
    for command in ("mark --by claude --bogus", "mark --by claude extra", "mark --by claude -x",
                    "mark --by", "plan extra", "plan --bogus", "hook claude extra", "hook gpt",
                    "hook --bogus", "reviews --by claude", "reviews a b", "cross-review --bogus",
                    "cross-review a b", "install-codex x", "uninstall-codex --by codex",
                    "mark --by claude --on-default", "bogus", "--bogus"):
        out = run(w, *command.split(), CODEX_HOME=str(TMP / "no-codex"))
        assert out.returncode == 1 and "nothing was run" in out.stderr, (command, out)
        assert not out.stdout and refs(w) == before, command


def test_mark_refuses_the_default_branch_and_a_detached_head():
    w = repo("default")
    before = refs(w)
    out = run(w, "mark", "--by", "claude")
    assert out.returncode and f"{w} is on main, the default branch" in out.stderr, out
    assert "--on-default-branch" in out.stderr and refs(w) == before
    sh(w, "git", "checkout", "-q", "--detach")
    for flags in ((), ("--on-default-branch",)):
        out = run(w, "mark", "--by", "claude", *flags)
        assert out.returncode and f"HEAD is detached in {w}" in out.stderr, out
    assert refs(w) == before
    sh(w, "git", "checkout", "-q", "main")
    assert run(w, "mark", "--by", "claude", "--on-default-branch").returncode == 0
    assert sh(w, "git", "log", "-1", "--format=%s") == "Review: no changes"
    # the remote's own default branch decides, where the clone knows it
    sh(w, "git", "checkout", "-q", "-b", "trunk")
    sh(w, "git", "push", "-q", "-u", "origin", "trunk")
    sh(w, "git", "remote", "set-head", "origin", "trunk")
    commit(w, "a.py", code(3))
    assert "is on trunk" in run(w, "mark", "--by", "claude").stderr
    sh(w, "git", "checkout", "-q", "-b", "work")
    assert run(w, "mark", "--by", "claude").returncode == 0 and by(w) == "claude"


FAKE = TMP / "fake-tool"
FAKE.write_text("""#!/usr/bin/env python3
import json, os, sys, time
if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({"loggedIn": os.environ.get("FAKE_LOGGED_IN") == "1"}))
    sys.exit(0)
name = os.environ["FAKE_NAME"] if len(sys.argv) < 2 or sys.argv[1] != "exec" else "codex"
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps([name] + sys.argv[1:] + [sys.stdin.read()]) + "\\n")
if name in os.environ.get("FAKE_FAIL", ""):
    sys.exit("out of credit")
time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))
print(f"{name} report: 0 findings")
""")
FAKE.chmod(0o755)


def cross(work, log, **env):
    base = {"REVIEW_GATE_CLAUDE": str(FAKE), "REVIEW_GATE_CODEX": str(FAKE), "FAKE_NAME": "claude",
            "FAKE_LOGGED_IN": "1", "FAKE_LOG": str(log)}
    return run(work, "cross-review", **{**base, **env})


def calls(log):
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_cross_review_covers_only_what_no_claude_review_did():
    w, log = repo("cross"), TMP / "cross.log"
    sh(w, "git", "checkout", "-q", "-b", "work")
    commit(w, "a.py", code(40, "a"), "a")
    mark(w, "claude")
    out = cross(w, log)
    assert out.returncode == 0 and "nothing to do" in out.stdout and not calls(log), out
    commit(w, "b.py", code(40, "b"), "b")
    mark(w, "codex")
    b = sh(w, "git", "rev-parse", "HEAD")
    commit(w, "notes.md", "words\n" * 50, "docs only")
    reviews, todo = rg.cross_todo(w, rg.base_commit(w)[1])
    assert [r["by"] for r in reviews] == ["claude", "codex"] and todo == [b]
    assert [len(r["covered"]) for r in reviews] == [1, 1]
    out = cross(w, log)
    assert out.returncode == 0 and "claude report: 0 findings" in out.stdout, out
    (call,) = calls(log)
    assert call[0] == "claude" and call[call.index("--model") + 1] == "opus"
    assert call[call.index("--effort") + 1] == "medium" and b[:12] in call[-1]
    assert call[call.index("--disallowedTools") + 1] == "Edit,Write,NotebookEdit"
    assert by(w) == "claude" and sh(w, "git", "show", "-s", "--format=%B").count(b[:12]) == 1
    covers = sh(w, "git", "log", "-1", "--format=%(trailers:key=Review-gate-covers,valueonly)")
    assert covers == sh(w, "git", "rev-parse", "origin/main")
    git_dir = Path(sh(w, "git", "rev-parse", "--absolute-git-dir"))
    (report,) = (git_dir / "review-gate").glob("cross-review-*-claude.md")
    assert "claude report" in report.read_text()
    assert rg.cross_todo(w, rg.base_commit(w)[1])[1] == []
    out = cross(w, log)
    assert "nothing to do" in out.stdout and len(calls(log)) == 1
    assert "1 commits" in run(w, "reviews").stdout and "covered: none" in run(w, "reviews").stdout


def test_cross_review_without_claude_runs_a_fresh_codex_session_and_says_so():
    for case, env in (("absent", {"REVIEW_GATE_CLAUDE": str(TMP / "no-such-claude")}),
                      ("signedout", {"FAKE_LOGGED_IN": "0"}), ("fails", {"FAKE_FAIL": "claude"})):
        w, log = repo(f"solo-{case}"), TMP / f"solo-{case}.log"
        commit(w, "a.py", code(40), "a")
        mark(w, "codex")
        out = cross(w, log, **env)
        assert out.returncode == 0 and "codex report" in out.stdout, (case, out)
        assert "Codex session" in out.stdout and by(w) == "codex", case
        call = calls(log)[-1]
        assert call[:4] == ["codex", "exec", "--ephemeral", "--sandbox"] and "read-only" in call
        assert 'model_reasoning_effort="medium"' in call
        assert "Codex session" in sh(w, "git", "show", "-s", "--format=%B")
        assert "nothing to do" in cross(w, log, **env).stdout, case


def test_cross_review_fails_loudly_and_records_nothing_when_no_review_can_be_had():
    w, log = repo("nobody"), TMP / "nobody.log"
    commit(w, "a.py", code(40), "a")
    head = sh(w, "git", "rev-parse", "HEAD")
    out = cross(w, log, FAKE_FAIL="claude codex")
    assert out.returncode and "Nothing recorded" in out.stderr and "out of credit" in out.stderr
    out = cross(w, log, FAKE_SLEEP="5", REVIEW_GATE_CROSS_TIMEOUT="1",
                REVIEW_GATE_CLAUDE=str(TMP / "no-such-claude"))
    assert out.returncode and "no report within 1 s" in out.stderr, out
    assert sh(w, "git", "rev-parse", "HEAD") == head
    (w / "a.py").write_text("dirty\n")
    assert "uncommitted" in cross(w, log).stderr


def test_install_codex_appends_after_the_users_hooks_backs_up_and_uninstalls_cleanly():
    home = TMP / "home"
    codex = home / ".codex"
    codex.mkdir(parents=True)
    env = {"HOME": str(home), "CODEX_HOME": str(codex)}
    own = {"hooks": {"PostToolUse": [{"hooks": [{"type": "command", "command": "mine"}]}],
                     "Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}}
    (codex / "hooks.json").write_text(json.dumps(own))
    out = run(TMP, "install-codex", **env)
    assert out.returncode and "install.sh" in out.stderr
    assert json.loads((codex / "hooks.json").read_text()) == own  # untouched
    wrapper = home / ".local/bin/review-gate"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text("#!/bin/sh\n")
    wrapper.chmod(0o755)
    assert run(TMP, "install-codex", **env).returncode == 0
    cfg = json.loads((codex / "hooks.json").read_text())
    post, pre = cfg["hooks"]["PostToolUse"], cfg["hooks"]["PreToolUse"]
    assert post[0] == own["hooks"]["PostToolUse"][0] and cfg["hooks"]["Stop"] == own["hooks"]["Stop"]
    for groups in (pre, post):
        assert groups[-1]["matcher"] == "Bash"
        assert groups[-1]["hooks"][0]["command"] == f"{wrapper} hook codex"
    assert len(list(codex.glob("hooks.json.bak-*"))) == 1
    assert "already" in run(TMP, "install-codex", **env).stdout
    assert run(TMP, "uninstall-codex", **env).returncode == 0
    assert json.loads((codex / "hooks.json").read_text()) == own
    assert "no review-gate hooks" in run(TMP, "uninstall-codex", **env).stdout


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            t = time.time()
            fn()
            print(f"ok {name} ({time.time() - t:.1f}s)")
