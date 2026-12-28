"""Run: python3 plugins/tick/tests/test_tick.py  (local probes only, ~30 s). Covers both
tools: the Claude Code tests set CLAUDE_CODE_SESSION_ID, the Codex ones CODEX_THREAD_ID and a
fake `codex` (TICK_CODEX_BIN) that records each queued message."""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from claude_tick import cli, cost  # noqa: E402
from claude_tick.watch import DEFAULTS, FIELDS, unknown_fields  # noqa: E402

TMP = Path(tempfile.mkdtemp())
# Never the real ~/.claude or ~/.codex: a temporary HOME, here and in every tick started.
# TICK_TOOL pins the tool, since these tests may run under either agent.
os.environ["HOME"] = str(TMP / "home0")
for k in ("CODEX_THREAD_ID", "CODEX_HOME", "TICK_TOOL"):
    os.environ.pop(k, None)
ENV = {**os.environ, "CLAUDE_TICK_HOME": str(TMP / "state"), "CLAUDE_CODE_SESSION_ID": "test",
       "TICK_TOOL": "claude"}
LOG = TMP / "run.log"
WATCH = TMP / "state" / "test" / "watch.toml"


def tick(cmd, timeout=30):
    p = subprocess.run([sys.executable, str(ROOT / "bin" / "tick"), cmd], env=ENV,
                       capture_output=True, text=True, timeout=timeout)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


def watch(extra="", settings="poll_s = 1\nkeep_warm_s = 3", log=None):
    WATCH.parent.mkdir(parents=True, exist_ok=True)
    WATCH.write_text(f"""[settings]\n{settings}\n
[[watch]]
name = "job"
log = "{log or LOG}"
done = "STAGEDONE"
fail = 'STAGEFAILED|exit\\[[^]]*\\]=[1-9]'
{extra}
""")


def append_later(text, delay=1.5, log=None):
    subprocess.Popen(["bash", "-c", f"sleep {delay}; printf '%s\\n' '{text}' >> {log or LOG}"])


def test_old_failures_are_baseline_and_new_ones_wake():
    LOG.write_text("exit[old]=1\n")
    watch()
    out = tick("run")
    assert out.startswith("NOTHING"), out
    append_later("exit[execute]=3")
    out = tick("run")
    assert out.startswith("DUE") and "job FAIL: exit[execute]=3" in out, out


def test_done_wakes_and_silences_the_process_alarm():
    watch('pgrep = "no-such-proc-xyz"')
    out = tick("run")
    assert "pgrep no-such-proc-xyz gone" in out, out
    out = tick("run")
    assert out.startswith("NOTHING"), out  # latched: reported once
    append_later("STAGEDONE 47")
    assert "job done: STAGEDONE 47" in tick("run")


def test_stall_and_due():
    log2 = TMP / "stage2.log"
    log2.write_text("start\n")
    past = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() - 120))
    watch("stall_min = 0.03", "poll_s = 1\nkeep_warm_s = 4", log=log2)
    WATCH.write_text(WATCH.read_text() + f'\n[[due]]\nat = "{past}"\nwhat = "read it"\n')
    out = tick("run")
    assert "due" in out and "read it" in out, out
    out = tick("run")
    assert "job: no output" in out and "read it" not in out, out


def fake_proc(name, args):
    exe = TMP / name
    exe.write_bytes(Path(args[0]).read_bytes())
    exe.chmod(0o755)
    return subprocess.Popen([str(exe), *args[1:]])


def test_silent_log_with_busy_cpu_is_a_suspected_hang():
    log3 = TMP / "hang.log"
    log3.write_text("start\n")
    p = fake_proc("tickbusyjob", ["/bin/bash", "-c", "while :; do :; done"])
    try:
        watch('pgrep = "tickbusyjob"\nstall_min = 0.05', "poll_s = 1\nkeep_warm_s = 8", log=log3)
        out = tick("run")
        assert "no output" in out and "still busy: hung?" in out, out
    finally:
        p.kill()


def test_alive_but_idle_job_and_error_lines():
    log4 = TMP / "idle.log"
    log4.write_text("start\n")
    p = fake_proc("tickidlejob", ["/bin/bash", "-c", "sleep 60; :"])
    try:
        watch('pgrep = "tickidlejob"\nstall_min = 0',
              "poll_s = 1\nkeep_warm_s = 8\njob_idle_min = 0.03\nsettle_s = 2", log=log4)
        out = tick("run")
        assert "job: alive but idle" in out, out
        append_later("CUDA error: an illegal memory access", delay=0.5, log=log4)
        out = tick("run")
        assert "job error lines: CUDA error" in out, out
    finally:
        p.kill()


def test_python_regexes_and_failures_not_crowded_out():
    log5 = TMP / "noisy.log"
    log5.write_text("start\n")
    watch('progress = \'step (?:\\d+)\'\nprogress_min = 60', log=log5)
    tick("run")
    lines = "\n".join(["STAGEFAILED here"] + [f"step {i}" for i in range(200)])
    log5.write_text(log5.read_text() + lines + "\n")
    out = tick("run")
    assert "job FAIL: STAGEFAILED here" in out, out


def test_check_shows_new_events_without_consuming_them():
    log6 = TMP / "check.log"
    log6.write_text("start\n")
    watch(log=log6)
    tick("run")
    log6.write_text(log6.read_text() + "exit[x]=1 STAGEFAILED\n")
    assert "job FAIL" in tick("check")
    assert "job FAIL" in tick("check")
    assert "job FAIL" in tick("run")


def inbox_poll(st, *folders, hosts=()):
    """One poll of watches that share a name, one per folder; returns the lines it reports."""
    watches = [{"name": "in", "inbox": str(f)} for f in folders]
    for w, host in zip(watches, hosts):
        w["host"] = host
    ev, _ = cli.poll({"settings": dict(cli.DEFAULTS), "watch": watches}, st, time.time())
    return ev.soft


def inbox(name, *files):
    box = TMP / name
    box.mkdir()
    for f in files:
        aged(box / f)
    return box


def aged(path, seconds=3600):
    """Writes a file with an old time, as `rsync -a` and `cp -p` leave it."""
    path.write_text("x")
    os.utime(path, (time.time() - seconds,) * 2)
    return path


def test_a_file_copied_with_its_old_time_is_reported_once():
    box, st = inbox("inbox-old-time", "before.md"), {}
    assert inbox_poll(st, box) == []
    aged(box / "note.md")
    aged(TMP / "moved.md").rename(box / "moved.md")
    assert inbox_poll(st, box) == ["in new: moved.md note.md"]
    assert inbox_poll(st, box) == []
    for f in ("note.md", "before.md"):
        (box / f).chmod(0o600)  # not news, whether reported or there before the watch
    assert inbox_poll(st, box) == []
    aged(box / "before.md", 60)  # rewritten
    assert inbox_poll(st, box) == ["in new: before.md"]


def test_inbox_files_survive_an_unreachable_host_or_folder():
    box, st = inbox("inbox-away", "before.md"), {}
    real = cli.probe.run
    cli.probe.run = lambda host, spec: None
    try:
        assert inbox_poll(st, box) == []  # away from the start on
        (box / "a.md").write_text("came while the host was away")
        assert inbox_poll(st, box) == []
    finally:
        cli.probe.run = real
    assert inbox_poll(st, box) == ["in new: a.md"]
    away = TMP / "inbox-elsewhere"
    box.rename(away)
    assert inbox_poll(st, box) == []  # no folder
    box.mkdir()
    assert inbox_poll(st, box) == []  # an empty mount point
    box.rmdir()
    aged(away / "b.md")
    away.rename(box)
    assert inbox_poll(st, box) == ["in new: b.md"]


def test_inboxes_of_one_name_keep_apart():
    one, two, st = inbox("inbox-one"), inbox("inbox-two"), {}
    real = cli.probe.run
    cli.probe.run = lambda host, spec: None if host in down else real("local", spec)
    down = {"h2"}
    try:
        assert inbox_poll(st, one, two, hosts=("h1", "h2")) == []
        aged(one / "a.md")
        (two / "a.md").write_text("x")
        assert inbox_poll(st, one, two, hosts=("h1", "h2")) == ["in new: a.md"]
        down.clear()
        assert inbox_poll(st, one, two, hosts=("h1", "h2")) == ["in new: a.md"]
        assert inbox_poll(st, one, two, hosts=("h1", "h2")) == []
    finally:
        cli.probe.run = real


def test_many_inbox_files_are_counted_and_reported_once():
    box, st = inbox("inbox-many"), {}
    inbox_poll(st, box)
    for i in range(1500):
        (box / f"f{i:04}").write_text("x")
    assert inbox_poll(st, box) == ["in new: f0000 f0001 f0002 f0003 f0004 f0005 (+1494 more)"]
    assert inbox_poll(st, box) == []


def test_an_older_state_file_keeps_its_last_look():
    box = inbox("inbox-older", "before.md")
    st = {"inbox_since": time.time() - 60, "jobs": {}, "hosts": {}}
    (box / "a.md").write_text("came since the older version's last look")
    assert inbox_poll(st, box) == ["in new: a.md"]


def test_a_renamed_inbox_watch_starts_from_the_last_poll():
    box, st = inbox("inbox-renamed", "before.md"), {}
    assert inbox_poll(st, box) == []
    (box / "a.md").write_text("came between two ticks")
    cfg = {"settings": dict(cli.DEFAULTS), "watch": [{"name": "stage2", "inbox": str(box)}]}
    cli.prune(cfg, st)
    assert cli.poll(cfg, st, time.time())[0].soft == ["stage2 new: a.md"]


def evaluator(st, minute):
    from claude_tick.watch import DEFAULTS, Evaluator
    return Evaluator({"settings": dict(DEFAULTS)}, st, now=1_000_000 + minute * 60)


def test_gpu_idle_waits_while_a_job_works_on_the_cpu():
    rule = {"idle_below": 10, "idle_min": 15, "idle_max_min": 90}
    st = {}
    for minute, expect in ((0, False), (30, False), (91, True)):
        ev = evaluator(st, minute)
        ev.gpus("local", rule, [("0", 0)], ["job"])
        assert bool(ev.events) == expect, (minute, ev.events)
    st = {}
    for minute, expect in ((0, False), (16, True)):
        ev = evaluator(st, minute)
        ev.gpus("local", rule, [("0", 0)], [])
        assert bool(ev.events) == expect, (minute, ev.events)


def test_silence_limit_learns_normal_gaps_but_not_hangs():
    w = {"name": "j", "log": "/x", "stall_min": 30}
    st, t0 = {}, 1_000_000
    writes = {0: 0, 26: 25}  # a normal 25-minute gap, under the 30-minute floor
    last = 0
    for minute in range(0, 27, 2):
        last = writes.get(minute, last)
        evaluator(st, minute).job(w, {"act": t0 + last * 60}, None)
    ev = evaluator(st, 25 + 45)  # 45 min quiet, under 2 x 25
    ev.job(w, {"act": t0 + 25 * 60}, None)
    assert not ev.events, ev.events
    ev = evaluator(st, 25 + 51)
    ev.job(w, {"act": t0 + 25 * 60}, None)
    assert ev.events and "limit 50m" in ev.events[0], ev.events
    ev = evaluator(st, 25 + 53)  # the hang ends: its gap must not raise the limit
    ev.job(w, {"act": t0 + 77 * 60}, None)
    assert max(st["jobs"][next(iter(st["jobs"]))]["silence"]["gaps"]) == 25 * 60


def test_plan_prefers_compaction_only_for_long_waits():
    s = cost.Session(context=200_000, model="claude-opus-5-5", post_compact=80_000, summary_out=7_000)
    short = cost.plan(s, 3 * 3600, 3240)
    long = cost.plan(s, 16 * 3600, 3240)
    assert short.keep_warm and not long.keep_warm, (short, long)
    assert long.cold_kind == "compact"
    small = cost.Session(context=60_000, model="claude-opus-5-5", post_compact=80_000, summary_out=7_000)
    assert cost.plan(small, 16 * 3600, 3240, idle_threshold=100_000).cold_kind == "cold"
    fable = cost.Session(context=200_000, model="claude-fable-5-2", post_compact=80_000, summary_out=7_000)
    assert cost.plan(fable, 12 * 3600, 3240).keep_warm


def test_log_glob_reads_new_stage_files_from_the_start():
    d = TMP / "stages"
    d.mkdir()
    (d / "a.log").write_text("STAGEFAILED long ago\n")
    watch(log=f"{d}/*.log")
    assert tick("run").startswith("NOTHING")
    subprocess.Popen(["bash", "-c", f"sleep 1.5; printf 'begin\\nexit[b]=2\\n' > {d}/b.log"])
    out = tick("run")
    assert "job FAIL: exit[b]=2" in out and "long ago" not in out, out


def test_progress_limit_learns_and_a_heartbeat_cannot_hide_a_hang():
    w = {"name": "j", "log": "/x", "progress": "done$", "stall_min": 30}
    st, t0 = {}, 1_000_000
    for minute in range(0, 61, 2):  # a task finishes every 10 minutes; the log grows every poll
        r = {"act": t0 + minute * 60, "progress": "task done" if minute % 10 == 0 else None}
        ev = evaluator(st, minute)
        ev.job(w, r, None)
        assert not ev.events, (minute, ev.events)
    for minute in range(62, 200, 2):  # heartbeat continues, no task finishes
        ev = evaluator(st, minute)
        ev.job(w, {"act": t0 + minute * 60}, None)
        if ev.events:
            break
    assert "no progress" in ev.events[0] and "limit 30m" in ev.events[0], ev.events
    assert minute == 90, minute


def test_a_slow_cadence_is_learned_after_its_second_long_gap():
    w = {"name": "j", "log": "/x", "progress": "done$", "stall_min": 30}
    st, wakes = {}, []
    for minute in range(0, 400, 2):  # a task finishes every 46 minutes, past the 30-min floor
        ev = evaluator(st, minute)
        ev.job(w, {"act": 1_000_000 + minute * 60, "progress": "t done" if minute % 46 == 0 else None}, None)
        wakes += [minute] * bool(ev.events)
    assert wakes == [30, 76], wakes


def test_count_and_progress_on_one_line_and_bad_groups_stay_local():
    from claude_tick import remote
    log = TMP / "both.log"
    log.write_text("")
    pats = {"fail": "FAIL", "progress": "done$", "count": r"(\d+)?/(\d+)"}
    first = remote.scan_logs(str(log), None, pats)
    log.write_text("task 12/100 done\ntask /100 done\nFAIL 3/100 done\n")
    r = remote.scan_logs(str(log), first["files"], pats)
    assert r["count"] == [3, 100] and r["progress"] == "FAIL 3/100 done" and r["fail"], r


def test_rotated_logs_keep_their_place_and_late_files_are_new():
    from claude_tick import remote
    d = TMP / "rot"
    d.mkdir()
    pats = {"fail": "FAIL"}
    r = remote.scan_logs(f"{d}/run.log*", None, pats)  # nothing yet: whatever appears is new
    assert r.get("missing") and r["files"] == {}, r
    (d / "run.log").write_text("FAIL early\n")
    r = remote.scan_logs(f"{d}/run.log*", r["files"], pats)
    assert r["fail"] == ["FAIL early"], r
    (d / "run.log").rename(d / "run.log.1")
    (d / "run.log").write_text("ok\n")
    r = remote.scan_logs(f"{d}/run.log*", r["files"], pats)
    assert r["fail"] == [], r


def test_projection_flags_an_eta_the_pace_cannot_meet():
    eta = time.strftime("%Y-%m-%d %H:%M", time.localtime(1_000_000 + 3 * 3600))
    w = {"name": "j", "count": "x", "eta": eta, "stall_min": 0}
    st, events = {}, []
    for minute, done in ((0, 100), (10, 110), (30, 130), (60, 160)):  # 60/h: 14h left
        ev = evaluator(st, minute)
        ev.job(w, {"count": [done, 1000]}, None)
        events.append((minute, ev.events))
    assert [m for m, e in events if e] == [60], events  # needs 40 min of pace, then once
    assert "projected to finish" in events[3][1][0] and "60/h" in events[3][1][0], events
    assert "1000" in ev.status["j"] and "60/h" in ev.status["j"], ev.status
    ev = evaluator(st, 62)
    ev.job(w, {"count": [5, 900]}, None)  # a new stage resets the pace
    assert "at" not in ev.status["j"] and not ev.events, ev.status


def test_count_total_sets_the_stop_and_removing_count_drops_the_pace():
    eta = time.strftime("%Y-%m-%d %H:%M", time.localtime(1_000_000 + 3 * 3600))
    w = {"name": "j", "count": "x", "eta": eta, "stall_min": 0}
    for stop, late in ((220, False), (None, True)):  # 60/h: 1h to 220, 14h to 1000
        st = {}
        entry = {**w, "count_total": stop} if stop else w
        for minute, done in ((0, 100), (60, 160)):
            evaluator(st, minute).job(entry, {"count": [done, 1000]}, None)
        assert ("late:j" in st["latched"]) == late, (stop, st["latched"])
    evaluator(st, 61).job({k: v for k, v in w.items() if k != "count"}, {}, None)
    assert "late:j" not in st["latched"] and "pace" not in next(iter(st["jobs"].values())), st


def test_check_reviews_the_watch_file():
    watch()
    out = tick("check")
    for gap in ("no `progress`", "no `count`", "no `tmux` or `pgrep`"):
        assert gap in out, out
    watch('skip_checks = ["count", "process"]')
    out = tick("check")
    assert "no `progress`" in out and "no `count`" not in out and "pgrep" not in out, out


def test_an_unknown_field_wakes_once_and_the_other_checks_go_on():
    log = TMP / "unknown.log"
    log.write_text("")
    watch('error = "READ ERROR"', log=log)
    msg = "[[watch]] job: unknown field `error` is ignored; did you mean `errors`?"
    out = tick("check")
    assert f"warning: watch.toml: {msg}" in out and out.count(msg) == 1, out
    out = tick("run")
    assert out.startswith("DUE") and out.count(msg) == 1, out
    assert msg in tick("check")  # still there, so still a warning
    append_later("STAGEDONE 1", log=log)
    out = tick("run")
    assert "job done: STAGEDONE 1" in out and "unknown" not in out, out
    watch('errors = "READ ERROR"', log=log)
    out = tick("run")
    assert out.startswith("NOTHING"), out
    watch('error = "READ ERROR"', log=log)  # misspelt again after it was mended
    assert msg in tick("run")


def test_unknown_fields_are_found_in_every_table():
    cfg = {"settings": {**DEFAULTS, "polls": 1}, "poll_s": 5, "watches": [{"name": "a"}],
           "watch": [{"name": "b", "stall_max_min": 5}],
           "gpu": [{"host": "h", "idle_minutes": 3}, {"name": "card"}],
           "due": [{"at": "2026-01-01 00:00", "what": "read", "colour": 1}]}
    assert unknown_fields(cfg) == [
        "watch.toml: [settings]: unknown field `polls` is ignored; did you mean `poll_s`?",
        "watch.toml: unknown entry `poll_s` is ignored; it is a field of [settings]",
        "watch.toml: unknown entry `watches` is ignored; did you mean `watch`?",
        "watch.toml: [[watch]] b: unknown field `stall_max_min` is ignored; it is a field of [settings]",
        "watch.toml: [[gpu]] h: unknown field `idle_minutes` is ignored; did you mean `idle_min`?",
        "watch.toml: [[gpu]] card: unknown field `name` is ignored; it is a field of [[watch]]",
        "watch.toml: [[due]] read: unknown field `colour` is ignored"], unknown_fields(cfg)


def test_the_template_documents_exactly_the_known_fields():
    documented, table = {}, None
    for line in cli.TEMPLATE.read_text().splitlines():
        if m := re.match(r"(?:# )?\[+(\w+)\]+", line):
            table = m[1]
        elif m := re.match(r"(?:# )?(\w+) = ", line):
            documented.setdefault(table, set()).add(m[1])
    assert documented == {t: set(f) for t, f in FIELDS.items()}, documented


def test_a_due_without_its_time_is_named():
    WATCH.write_text('[[due]]\nwhen = "2026-01-01 00:00"\nwhat = "read"\n')
    try:
        cli.load_cfg(WATCH.parent)
    except ValueError as e:
        assert "`at` and `what`" in str(e) and "unknown field `when`" in str(e), e
    else:
        raise AssertionError("a [[due]] without `at` was accepted")


def test_a_file_with_only_a_misspelt_table_says_so_when_it_stops():
    w = TMP / "state" / "only-typo" / "watch.toml"
    w.parent.mkdir(parents=True)
    w.write_text('[[watches]]\nname = "a"\n')
    for env in ({**ENV, "CLAUDE_CODE_SESSION_ID": "only-typo"}, {**CENV, "CODEX_THREAD_ID": "only-typo"}):
        p = subprocess.run([sys.executable, str(ROOT / "bin" / "tick"), "run"], env=env,
                           capture_output=True, text=True, timeout=30)
        assert p.returncode == 2 and "unknown entry `watches`" in p.stdout, (p.stdout, p.stderr)


def test_done_rearms_after_the_log_is_truncated_or_replaced():
    log = TMP / "rearm.log"
    log.write_text("start\n")
    watch(log=log)
    assert tick("run").startswith("NOTHING")
    append_later("STAGEDONE first", log=log)
    assert "job done: STAGEDONE first" in tick("run")
    assert tick("run").startswith("NOTHING")  # an unchanged finished job is reported once
    log.write_text("again\n")  # restarted: truncated and rewritten
    append_later("STAGEDONE second", delay=2, log=log)
    out = tick("run")
    assert "job done: STAGEDONE second" in out, out
    new = TMP / "rearm.new"
    new.write_text("a new file at the same path, longer than the old one\n" * 3)
    new.replace(log)
    append_later("STAGEDONE third", delay=2, log=log)
    out = tick("run")
    assert "job done: STAGEDONE third" in out and "second" not in out, out


def test_done_rearms_when_the_tmux_session_is_recreated():
    w = {"name": "j", "log": "/x", "done": "END", "tmux": "j", "stall_min": 0}
    st = {}
    ev = evaluator(st, 0)
    ev.job(w, {"done": ["END 1"], "tmux_created": 500, "alive": {"tmux": True}}, None)
    assert ev.events == ["j done: END 1"], ev.events
    for minute in range(2, 60, 2):  # finished, session left open or closed: reported once
        ev = evaluator(st, minute)
        ev.job(w, {"tmux_created": 500, "alive": {"tmux": minute < 30}} if minute < 30
               else {"alive": {"tmux": False}}, None)
        assert not ev.events and ev.status["j"].startswith("done"), (minute, ev.events, ev.status)
    t_new = 1_000_000 + 61 * 60  # recreated under the same name
    ev = evaluator(st, 62)
    ev.job(w, {"tmux_created": t_new, "alive": {"tmux": True}}, None)
    assert not ev.events and "re-armed: tmux j recreated" in ev.status["j"], (ev.events, ev.status)
    ev = evaluator(st, 64)
    ev.job(w, {"tmux_created": t_new, "alive": {"tmux": False}}, None)
    assert ev.events == ["j: tmux j gone"], ev.events  # running again: its alarms are back
    ev = evaluator(st, 66)
    ev.job(w, {"done": ["END 2"], "tmux_created": t_new, "alive": {"tmux": True}}, None)
    assert ev.events == ["j done: END 2"], ev.events


def test_remote_reads_the_tmux_session_creation_time():
    from claude_tick import remote
    bin_dir = TMP / "fakebin"
    bin_dir.mkdir()
    (bin_dir / "tmux").write_text("#!/bin/sh\necho \"$$ 1765000000\"\n")
    (bin_dir / "tmux").chmod(0o755)
    path = os.environ["PATH"]
    os.environ["PATH"] = f"{bin_dir}:{path}"
    try:
        pids, alive, created = remote.roots({"tmux": "j"})
    finally:
        os.environ["PATH"] = path
    assert alive == {"tmux": True} and created == 1765000000 and pids, (pids, created)


def test_check_warns_when_a_done_job_writes_again():
    log = TMP / "stale.log"
    log.write_text("start\n")
    watch(log=log)
    tick("run")
    append_later("STAGEDONE", log=log)
    assert "job done" in tick("run")
    assert "marked done" not in tick("check")
    log.write_text(log.read_text() + "trailing line\n")
    assert "marked done" not in tick("check")  # a line soon after the done line is part of it
    later = time.time() + 600
    os.utime(log, (later, later))
    out = tick("check")
    assert "warning: marked done at" in out and "log was written 10m after" in out, out


def scan_poll(st, w, minute):
    """One poll of a log job in-process, as `tick run` does it."""
    from claude_tick import remote
    from claude_tick.watch import patterns
    js = st.get("jobs", {}).get(wid(w), {})
    r = remote.scan_logs(w["log"], js.get("offs"), patterns(w), js.get("heads"), js.get("paths"))
    ev = evaluator(st, minute)
    ev.job(w, r, None)
    return ev


def wid(w):
    from claude_tick.watch import wid as job_id
    return job_id(w)


def test_a_log_rewritten_whole_reports_its_done_line_once():
    d = TMP / "whole"
    d.mkdir()
    status, w, st = d / "status.txt", {"name": "j", "log": str(d / "status.txt"),
                                       "done": "ALL DONE", "stall_min": 0}, {}

    def rewrite(text):  # a status file replaced atomically: a new inode every time
        tmp = d / "status.tmp"
        tmp.write_text(text)
        tmp.replace(status)

    rewrite("running 1/3\n")
    scan_poll(st, w, 0)
    rewrite("running 3/3\nALL DONE\n")
    assert scan_poll(st, w, 2).events == ["j done: ALL DONE"]
    for minute in range(4, 30, 2):  # same start, then a start that changes on every write
        rewrite("running 3/3\nALL DONE\n" if minute < 16 else f"updated {minute}\nALL DONE\n")
        ev = scan_poll(st, w, minute)
        assert not ev.events and ev.status["j"] == "done", (minute, ev.events, ev.status)


def test_a_rotated_log_does_not_rearm_a_finished_job():
    d = TMP / "rotdone"
    d.mkdir()
    w, st = {"name": "j", "log": f"{d}/train.log*", "done": "FINISHED", "stall_min": 0}, {}
    (d / "train.log").write_text("start\n")
    scan_poll(st, w, 0)
    (d / "train.log").write_text("start\nFINISHED\n")
    assert scan_poll(st, w, 2).events == ["j done: FINISHED"]
    (d / "train.log").rename(d / "train.log.1")
    (d / "train.log").write_text("")
    ev = scan_poll(st, w, 4)
    assert not ev.events and ev.status["j"] == "done" and not ev.rearmed, (ev.status, ev.rearmed)


def test_a_log_rewritten_in_place_past_its_old_size_rearms():
    log = TMP / "regrow.log"
    w, st = {"name": "j", "log": str(log), "done": "STAGEDONE", "stall_min": 0}, {}
    log.write_text("start\n")
    scan_poll(st, w, 0)
    log.write_text("start\nSTAGEDONE 1\n")
    assert scan_poll(st, w, 2).events == ["j done: STAGEDONE 1"]
    ino = log.stat().st_ino
    log.write_text("restarted with a longer first line\nstep\nstep\nSTAGEDONE 1\n")  # `>` and rerun
    assert log.stat().st_ino == ino
    ev = scan_poll(st, w, 4)
    assert ev.events == ["j done: STAGEDONE 1"] and "rewritten" in ev.rearmed["j"], (ev.events, ev.rearmed)


def test_done_compares_host_times_with_the_host_clock():
    w, t0 = {"name": "j", "log": "/x", "done": "END", "tmux": "j", "stall_min": 0}, 1_000_000
    st = {}
    evaluator(st, 0).job(w, {"done": ["END"], "now": t0, "mtime": t0}, None)
    for after, stale in ((60, False), (600, True)):  # trailing lines vs writing again
        ev = evaluator(st, 2)
        ev.job(w, {"now": t0 + 120, "mtime": t0 + after}, None)
        assert ("j" in ev.stale) == stale, (after, ev.stale)
    behind = t0 - 3600  # the job's host runs an hour behind: a session made after done re-arms
    st = {}
    evaluator(st, 0).job(w, {"done": ["END"], "now": behind}, None)
    ev = evaluator(st, 10)
    ev.job(w, {"now": behind + 600, "tmux_created": behind + 300, "alive": {"tmux": True}}, None)
    assert "tmux j recreated" in ev.rearmed.get("j", ""), ev.rearmed
    ahead = t0 + 3600  # an hour ahead: the session seen at done is not newer than done
    st = {}
    evaluator(st, 0).job(w, {"done": ["END"], "now": ahead, "tmux_created": ahead - 60}, None)
    ev = evaluator(st, 10)
    ev.job(w, {"now": ahead + 600, "tmux_created": ahead - 60, "alive": {"tmux": True}}, None)
    assert not ev.stale and not ev.rearmed and ev.status["j"] == "done", (ev.stale, ev.status)

def tick_as(session, *args, home=None):
    env = {**ENV, "CLAUDE_CODE_SESSION_ID": session, **({"HOME": str(home)} if home else {})}
    return subprocess.run([sys.executable, str(ROOT / "bin" / "tick"), *args], env=env,
                          capture_output=True, text=True, timeout=30)


def test_run_stops_at_once_with_nothing_to_watch():
    p = tick_as("no-watch-file", "run")
    assert p.returncode == 2 and p.stdout.startswith("STOPPED") and "no watch file" in p.stdout \
        and "tick init" in p.stdout, (p.returncode, p.stdout)
    assert "no watch file" in tick_as("no-watch-file", "last").stdout
    empty = TMP / "state" / "empty-watch" / "watch.toml"
    empty.parent.mkdir(parents=True)
    empty.write_text("[settings]\npoll_s = 1\n")
    t = time.time()
    p = tick_as("empty-watch", "run")
    assert p.returncode == 2 and "no [[watch]], [[gpu]] or pending [[due]]" in p.stdout, p.stdout
    assert time.time() - t < 5


def test_a_continued_session_is_offered_the_earlier_watch_file():
    home, state = TMP / "home", TMP / "state"
    for project, session in (("proj-a", "old-a"), ("proj-a", "new-a"), ("proj-b", "newer-b"),
                             ("proj-a", "stale-a")):
        (home / ".claude" / "projects" / project).mkdir(parents=True, exist_ok=True)
        (home / ".claude" / "projects" / project / f"{session}.jsonl").write_text("")
    for session, age_h in (("old-a", 3), ("newer-b", 1), ("stale-a", 72)):
        (state / session).mkdir(parents=True)
        w = state / session / "watch.toml"
        w.write_text(f'[[watch]]\nname = "{session}"\nlog = "{LOG}"\n')
        (state / session / "state.json").write_text('{"fired": {"x": 1}}')
        os.utime(w, (time.time() - age_h * 3600,) * 2)
    p = tick_as("new-a", "run", home=home)
    assert p.returncode == 2 and "`tick adopt old-a`" in p.stdout and "newer-b" not in p.stdout, p.stdout
    p = tick_as("new-a", "check", home=home)
    assert p.returncode != 0 and "`tick adopt old-a`" in p.stderr, p.stderr
    p = tick_as("new-a", "init", home=home)
    assert p.returncode == 0 and "`tick adopt old-a`" in p.stderr, p.stderr
    p = tick_as("new-a", "adopt", home=home)  # over the untouched template
    assert p.returncode == 0 and "old-a" in p.stdout, p.stderr
    assert (state / "new-a" / "watch.toml").read_text() == (state / "old-a" / "watch.toml").read_text()
    assert (state / "new-a" / "state.json").read_text() == '{"fired": {"x": 1}}'
    p = tick_as("new-a", "adopt", "newer-b", home=home)  # never over an edited watch file
    assert p.returncode != 0 and "exists" in p.stderr, p.stderr
    p = tick_as("other-a", "adopt", "stale-a", home=home)  # an explicit id: any age
    assert p.returncode == 0, p.stderr


def test_adopt_needs_an_id_when_the_project_is_unknown():
    home, state = TMP / "home2", TMP / "state"
    (home / ".claude" / "projects" / "proj-c").mkdir(parents=True)
    (home / ".claude" / "projects" / "proj-c" / "elsewhere-c.jsonl").write_text("")
    (state / "elsewhere-c").mkdir(parents=True)
    (state / "elsewhere-c" / "watch.toml").write_text(f'[[watch]]\nname = "c"\nlog = "{LOG}"\n')
    p = tick_as("no-transcript", "adopt", home=home)
    assert p.returncode != 0 and "project is unknown" in p.stderr and "elsewhere-c" in p.stderr, p.stderr
    assert not (state / "no-transcript" / "watch.toml").exists()
    p = tick_as("no-transcript", "run", home=home)
    assert p.returncode == 2 and "project is unknown" in p.stdout, p.stdout
    p = tick_as("no-transcript", "adopt", "elsewhere-c", home=home)
    assert p.returncode == 0 and (state / "no-transcript" / "watch.toml").exists(), p.stderr

# --- Codex CLI -----------------------------------------------------------------------

CODEX_HOME = TMP / "codex-home"
QUEUED = TMP / "queued.jsonl"
FAKE_CODEX = TMP / "fake-codex"
FAKE_CODEX.write_text(f"""#!{sys.executable}
import json, os, sys
if os.environ.get("FAKE_FAIL"):
    sys.exit("failed to initialize sqlite local db")
a = sys.argv[1:]
with open({str(QUEUED)!r}, "a") as f:
    f.write(json.dumps({{"thread": a[a.index("--thread") + 1], "message": a[a.index("--message") + 1]}}) + "\\n")
if os.environ.get("FAKE_TURN"):  # the session takes a turn: its rollout grows
    with open(os.environ["FAKE_TURN"], "a") as f:
        f.write("{{}}\\n")
""")
FAKE_CODEX.chmod(0o755)
CENV = {**ENV, "TICK_TOOL": "codex", "CODEX_THREAD_ID": "cx", "CODEX_HOME": str(CODEX_HOME),
        "TICK_CODEX_BIN": str(FAKE_CODEX)}


def codex_tick(thread, *args, env=None):
    return subprocess.run([sys.executable, str(ROOT / "bin" / "tick"), *args],
                          env={**CENV, "CODEX_THREAD_ID": thread, **(env or {})},
                          capture_output=True, text=True, timeout=30)


def codex_watch(thread, extra="", log=None):
    w = TMP / "state" / thread / "watch.toml"
    w.parent.mkdir(parents=True, exist_ok=True)
    w.write_text(f'[settings]\npoll_s = 1\nkeep_warm_s = 2\n\n[[watch]]\nname = "job"\n'
                 f'log = "{log or LOG}"\ndone = "STAGEDONE"\n{extra}\n')
    return w


def queued(thread, n, timeout=20):
    """The first n messages queued into the thread, waiting for them."""
    end = time.time() + timeout
    while time.time() < end:
        got = [json.loads(x) for x in QUEUED.read_text().splitlines()] if QUEUED.exists() else []
        got = [g["message"] for g in got if g["thread"] == thread]
        if len(got) >= n:
            return got
        time.sleep(0.2)
    raise AssertionError(f"{thread}: {len(got)} of {n} messages queued: {got}")


def rollout(thread, lines=""):
    path = CODEX_HOME / "sessions" / "2026" / "12" / "19" / f"rollout-2026-12-19T10-00-00-{thread}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"type": "session_meta", "payload": {"cwd": "/work/proj-x"}}) + "\n" + lines)
    return path


def gone(thread, timeout=20):
    end = time.time() + timeout
    while time.time() < end and cli.running_pid(TMP / "state" / thread):
        time.sleep(0.2)
    return cli.running_pid(TMP / "state" / thread) is None


def test_the_nearest_agent_process_decides_the_tool():
    both = {k: v for k, v in ENV.items() if k != "TICK_TOOL"}
    both.update(CODEX_THREAD_ID="cx-id", CLAUDE_CODE_SESSION_ID="cl-id")
    probe = [sys.executable, "-c", f"import sys; sys.path.insert(0, {str(ROOT)!r}); "
             "from claude_tick import agent; print(agent.tool(), agent.session_id())"]
    for name in ("codex", "claude"):  # a parent process with that name, holding both ids
        shim = TMP / "agents" / name
        shim.parent.mkdir(exist_ok=True)
        shim.write_text('#!/bin/sh\n"$@"\nexit $?\n')
        shim.chmod(0o755)
        out = subprocess.run([str(shim), *probe], env=both, capture_output=True, text=True).stdout
        assert out.split() == [name, "cx-id" if name == "codex" else "cl-id"], (name, out)
    p = codex_tick("cx-id", "path")  # TICK_TOOL pins it
    assert p.stdout.strip() == str(TMP / "state" / "cx-id" / "watch.toml"), p.stdout


def test_codex_run_detaches_queues_nothing_and_goes_on_then_ends_on_due():
    LOG.write_text("")
    codex_watch("cx-run")
    path = rollout("cx-run")
    t = time.time()
    p = codex_tick("cx-run", "run", env={"FAKE_TURN": str(path)})
    assert p.returncode == 0 and "detached" in p.stdout and time.time() - t < 5, (p.stdout, p.stderr)
    first, second = queued("cx-run", 2)
    assert first.startswith("tick: NOTHING") and second.startswith("tick: NOTHING"), (first, second)
    assert "not by the user" in first and cli.running_pid(TMP / "state" / "cx-run")
    append_later("STAGEDONE 9", delay=0.1)
    msgs = queued("cx-run", 3)
    due = next(m for m in msgs if m.startswith("tick: DUE"))
    assert "job done: STAGEDONE 9" in due, msgs
    assert gone("cx-run"), "the tick goes on after a DUE"
    assert codex_tick("cx-run", "last").stdout.startswith("DUE")


def test_codex_is_told_of_an_unknown_field():
    LOG.write_text("")
    codex_watch("cx-unknown", 'error = "READ ERROR"')
    rollout("cx-unknown")
    assert codex_tick("cx-unknown", "run").returncode == 0
    msg = queued("cx-unknown", 1)[0]
    assert msg.startswith("tick: DUE") and "unknown field `error`" in msg, msg
    assert gone("cx-unknown")


def test_codex_queues_no_second_nothing_while_the_first_is_unanswered():
    LOG.write_text("")
    codex_watch("cx-closed")
    rollout("cx-closed")
    assert codex_tick("cx-closed", "run").returncode == 0
    time.sleep(7)  # three keep-warm intervals, the session silent (closed, or one long command)
    msgs = queued("cx-closed", 1)
    assert len(msgs) == 1 and msgs[0].startswith("tick: NOTHING"), msgs
    assert cli.running_pid(TMP / "state" / "cx-closed")  # still watching
    append_later("STAGEDONE 3", delay=0.1)
    msgs = queued("cx-closed", 2)
    assert msgs[1].startswith("tick: DUE") and gone("cx-closed"), msgs


def test_codex_skips_keep_warm_while_the_session_works_and_reports_a_crash():
    LOG.write_text("")
    codex_watch("cx-busy")
    path = rollout("cx-busy")
    assert codex_tick("cx-busy", "run").returncode == 0
    queued("cx-busy", 1)
    stop = time.time() + 6  # the session works on: its rollout keeps growing, not in answer
    while time.time() < stop:
        with open(path, "a") as f:
            f.write("{}\n")
        os.utime(path, (time.time() + 120,) * 2)  # written well after the queued line
        time.sleep(0.5)
    assert len(queued("cx-busy", 1)) == 1, queued("cx-busy", 1)  # no NOTHING piled up
    os.utime(path, (time.time() - 600,) * 2)
    msgs = queued("cx-busy", 2)  # then idle: the next NOTHING is queued, the tick goes on
    assert msgs[1].startswith("tick: NOTHING") and cli.running_pid(TMP / "state" / "cx-busy"), msgs
    st = TMP / "state" / "cx-busy" / "state.json"  # saving the state now fails: a crash
    st.unlink()
    st.mkdir()
    msgs = queued("cx-busy", 3)
    assert gone("cx-busy") and msgs[2].startswith("tick: DUE") and "crashed" in msgs[2], msgs


def test_codex_run_fails_loudly_when_it_could_not_work():
    p = codex_tick("cx-none", "run")
    assert p.returncode == 2 and p.stdout.startswith("STOPPED"), (p.returncode, p.stdout)
    codex_watch("cx-norollout")
    p = codex_tick("cx-norollout", "run")
    assert p.returncode == 1 and "no rollout" in p.stderr, (p.returncode, p.stderr)
    codex_watch("cx-badlog")
    rollout("cx-badlog")
    (TMP / "state" / "cx-badlog" / "tick.log").mkdir()
    p = codex_tick("cx-badlog", "run")
    assert p.returncode == 1 and "IsADirectoryError" in p.stderr, (p.returncode, p.stderr)
    assert not cli.running_pid(TMP / "state" / "cx-badlog")
    ro = TMP / "codex-ro"
    (ro / "sessions").mkdir(parents=True)
    (ro / "state_5.sqlite").write_text("")
    (ro / "state_5.sqlite").chmod(0o444)
    codex_watch("cx-ro")
    p = codex_tick("cx-ro", "run", env={"CODEX_HOME": str(ro)})
    assert p.returncode == 1 and "can't write Codex's state" in p.stderr and "prefix_rule" in p.stderr, p.stderr


def test_a_failed_queue_ends_with_a_due_line_and_the_guard_then_speaks():
    LOG.write_text("")
    codex_watch("cx-qfail")
    rollout("cx-qfail")
    p = codex_tick("cx-qfail", "run", env={"FAKE_FAIL": "1", "TICK_QUEUE_RETRY_S": "0.5"})
    assert p.returncode == 0, p.stderr
    assert gone("cx-qfail")  # after 3 tries
    last = codex_tick("cx-qfail", "last").stdout
    assert last.startswith("DUE") and "could not queue" in last and "sqlite" in last, last
    assert stop_hook("cx-qfail", codex=True)["decision"] == "block"


def test_a_failure_ends_a_job_until_it_is_restarted():
    w = {"name": "f", "log": "x", "tmux": "f"}
    st = {}
    evaluator(st, 0).job(w, {"fail": ["BOOM"], "tmux_created": 100.0}, None)
    assert cli.pending({"watch": [w]}, st) == [], st
    evaluator(st, 1).job(w, {"tmux_created": 100.0}, None)
    assert cli.pending({"watch": [w]}, st) == []  # same session: still failed
    evaluator(st, 2).job(w, {"tmux_created": 200.0}, None)  # tmux session recreated
    assert cli.pending({"watch": [w]}, st) == ["f"], st
    evaluator(st, 3).job(w, {"fail": ["BOOM2"]}, None)
    evaluator(st, 4).job(w, {"truncated": ["x"]}, None)  # log rewritten from the start
    assert cli.pending({"watch": [w]}, st) == ["f"], st


def test_codex_sleep_policy_reads_the_rollout_and_never_compacts():
    rollout("cx-cost", "\n".join(json.dumps(x) for x in (
        {"type": "turn_context", "payload": {"model": "gpt-6.3-astra"}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "last_token_usage": {"input_tokens": 210_000, "cached_input_tokens": 200_000}}}})) + "\n")
    os.environ["CODEX_HOME"] = str(CODEX_HOME)
    try:
        s = cost.read_session("cx-cost", "codex")
    finally:
        del os.environ["CODEX_HOME"]
    assert (s.context, s.model, s.tool) == (210_000, "gpt-6.3-astra", "codex"), s
    assert cost.idle_compaction_threshold("codex") is None
    p = cost.plan(s, 3 * 3600, cli.CODEX_KEEP_WARM_S, cli.CODEX_QUIET_WAKE, idle_threshold=None)
    assert p.cold_kind == "cold" and p.cold_cost == 1.25 * 210_000 and p.wakes == 7, p
    assert p.keep_warm  # 7 x (0.05 x 210k + 1k) = 80k <= 262k
    assert not cost.plan(s, 24 * 3600, cli.CODEX_KEEP_WARM_S, cli.CODEX_QUIET_WAKE,
                         idle_threshold=None).keep_warm  # 57 x 11.5k > 262k
    w = codex_watch("cx-cost")
    assert cli.load_cfg(w.parent, "codex")["settings"]["keep_warm_s"] == 2  # the file's own value
    w.write_text(f'[[watch]]\nname = "job"\nlog = "{LOG}"\n')
    assert cli.load_cfg(w.parent, "codex")["settings"]["keep_warm_s"] == cli.CODEX_KEEP_WARM_S
    assert cli.load_cfg(w.parent, "claude")["settings"]["keep_warm_s"] == 3240
    assert cli.project_of("cx-cost") is None  # CODEX_HOME unset again: no rollout found


def test_a_codex_session_adopts_a_claude_sessions_watch_file():
    home = TMP / "home3"
    (home / ".claude" / "projects" / "-work-proj-x").mkdir(parents=True)
    (home / ".claude" / "projects" / "-work-proj-x" / "claude-x.jsonl").write_text("")
    (TMP / "state" / "claude-x").mkdir(parents=True)
    (TMP / "state" / "claude-x" / "watch.toml").write_text(f'[[watch]]\nname = "x"\nlog = "{LOG}"\n')
    rollout("cx-adopt")
    p = codex_tick("cx-adopt", "adopt", env={"HOME": str(home)})
    assert p.returncode == 0 and "claude-x" in p.stdout, (p.stdout, p.stderr)


def stop_hook(session, codex=False, **extra):
    data = {"session_id": session, "hook_event_name": "Stop", "stop_hook_active": False,
            "transcript_path": f"/x/rollout-1-{session}.jsonl" if codex else f"/x/{session}.jsonl",
            **({"turn_id": "t"} if codex else {}), **extra}
    p = subprocess.run([sys.executable, str(ROOT / "bin" / "tick"), "hook"], input=json.dumps(data),
                       env={k: v for k, v in ENV.items() if k != "CLAUDE_CODE_SESSION_ID"},
                       capture_output=True, text=True, timeout=30)
    assert p.returncode == 0 and not p.stderr, p.stderr
    return json.loads(p.stdout) if p.stdout.strip() else None


def test_stop_guard_refuses_once_while_watches_are_pending_and_no_tick_runs():
    sd = TMP / "state" / "guard"
    assert stop_hook("guard-none") is None  # no watch file: nothing to guard
    LOG.write_text("")
    w = codex_watch("guard")
    w.write_text(w.read_text().replace("keep_warm_s = 2", "keep_warm_s = 60"))
    assert stop_hook("guard") is None  # no tick ever ran here
    (sd / "last").write_text("DUE 10:00 | something\n")
    out = stop_hook("guard")
    assert out["decision"] == "block" and "job" in out["reason"] \
        and "run_in_background" in out["reason"] and "tick off" in out["reason"], out
    assert "detaches" in stop_hook("guard", codex=True)["reason"]
    assert stop_hook("guard", stop_hook_active=True) is None  # never twice in a turn
    assert stop_hook("guard", hook_event_name="SubagentStop") is None
    runner = subprocess.Popen([sys.executable, str(ROOT / "bin" / "tick"), "run"],
                              env={**ENV, "CLAUDE_CODE_SESSION_ID": "guard"}, stdout=subprocess.PIPE)
    try:
        end = time.time() + 10  # running, and its first poll saved the job's state
        while time.time() < end and not (cli.running_pid(sd) and cli.load_state(sd).get("jobs")):
            time.sleep(0.1)
        assert stop_hook("guard") is None  # a tick runs
    finally:
        runner.kill()
        runner.wait()
    assert stop_hook("guard")["decision"] == "block"  # it ended: refused again
    old = time.time() - (cli.GUARD_H + 1) * 3600
    os.utime(sd / "last", (old, old))
    assert stop_hook("guard") is None  # the tick ended long ago
    (sd / "last").write_text("DUE 10:00 | something\n")
    p = subprocess.run([sys.executable, str(ROOT / "bin" / "tick"), "off"],
                       env={**ENV, "CLAUDE_CODE_SESSION_ID": "guard"}, capture_output=True, text=True)
    assert p.stdout.startswith("STOPPED") and stop_hook("guard") is None  # turned off on purpose
    (sd / "last").write_text("NOTHING 10:00\n")
    st = json.loads((sd / "state.json").read_text())
    job = next(iter(st["jobs"]))
    st["latched"] = ["tmux:job"]  # its process is gone: it can't finish any more
    (sd / "state.json").write_text(json.dumps(st))
    assert stop_hook("guard") is None
    st["latched"], st["jobs"][job]["failed"] = [], "STAGEFAILED"  # it reported a failure
    (sd / "state.json").write_text(json.dumps(st))
    assert stop_hook("guard") is None
    del st["jobs"][job]["failed"]
    st["latched"], st["jobs"][job]["done"] = [], ["STAGEDONE"]
    (sd / "state.json").write_text(json.dumps(st))
    assert stop_hook("guard") is None  # everything finished: the turn may end
    w.write_text('[[gpu]]\nidle_below = 10\n')
    assert stop_hook("guard") is None  # a GPU rule alone never ends
    w.write_text(cli.TEMPLATE.read_text())
    assert stop_hook("guard") is None  # a bare `tick init`
    w.write_text("not toml [")
    assert stop_hook("guard") is None  # a broken watch file never traps the session


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            t = time.time()
            fn()
            print(f"ok {name} ({time.time() - t:.1f}s)")
