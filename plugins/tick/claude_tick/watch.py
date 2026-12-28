"""Turn probe results into events. State persists across tick restarts."""
import difflib
import re
import time
from datetime import datetime

DEFAULTS = {
    "poll_s": 120,
    "keep_warm_s": 3240,
    "max_sleep_h": 24,
    "settle_s": 300,
    "overdue_grace_min": 30,
    "unreachable_after": 3,
    "quiet_wake_tokens": 7000,
    "keep_warm_bias": 1.0,
    "stall_min": 30,
    "stall_factor": 2.0,
    "stall_max_min": 240,
    "busy_cores": 0.5,
    "idle_cores": 0.1,
    "job_idle_min": 20,
    "eta_window_h": 3,
}
# Every field the tick reads, per table. A new one goes here and into examples/watch.toml.
FIELDS = {
    "settings": tuple(DEFAULTS),
    "watch": ("name", "host", "log", "done", "fail", "errors", "progress", "progress_min",
              "count", "count_total", "stall_min", "activity", "tmux", "pgrep", "gpu", "inbox",
              "eta", "skip_checks"),
    "gpu": ("host", "idle_below", "idle_min", "idle_max_min"),
    "due": ("at", "what"),
}
DEFAULT_ERRORS = (r"Traceback \(most recent call last\)|out of memory|CUDA error|"
                  r"Segmentation fault|core dumped|panicked at|FATAL")
GAPS_KEPT = 30
BUSY_GPU = 10
RUNNING_ONLY = ("stalled", "idle", "noprogress", "overdue", "late")
MIN_PACE_S = 2400
LATE_MARGIN = 0.15
TRAILING_S = 300  # log lines this soon after the done line are part of the finish
DONE_KEYS = ("done", "done_at", "done_host", "done_tmux", "done_mtime", "done_line", "failed", "failed_tmux")


def parse_time(s):
    return datetime.strptime(s.strip(), "%Y-%m-%d %H:%M").timestamp() if s else None


def hhmm(t):
    return datetime.fromtimestamp(t).strftime("%H:%M")


def span(s):
    s = int(s)
    return f"{s // 3600}h{s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m"


def when(t):
    """HH:MM, with the date when it isn't within the next 20 hours."""
    fmt = "%H:%M" if abs(t - time.time()) < 20 * 3600 else "%m-%d %H:%M"
    return datetime.fromtimestamp(t).strftime(fmt)


def pace_text(js):
    p = js.get("pace", {})
    s = p.get("samples")
    if not s:
        return ""
    done = f"{s[-1][1]}/{p.get('total') or s[-1][2]}"
    return f"{done} at {p['per_h']:.0f}/h, done ~{when(p['at'])}" if p.get("at") else done


def wid(w):
    """Per-job state resets when the job's name, log or done marker changes."""
    return f"{w['name']}|{w.get('log', '')}|{w.get('done', '')}"


def inbox_key(w):
    """An inbox is its place: watches of one name may look at several hosts or folders."""
    return f"{w['name']}|{w.get('host') or 'local'}|{w['inbox']}"


def header(table):
    return "[settings]" if table == "settings" else f"[[{table}]]"


def unknown_fields(cfg):
    """One message per table or field the tick doesn't read. A misspelt field would otherwise
    switch its check off without a word."""
    def message(where, key, known, kind):
        home = [header(t) for t, fields in FIELDS.items() if key in fields]
        near = difflib.get_close_matches(key, known, 1)
        hint = (f"; it is a field of {' and '.join(home)}" if home else
                f"; did you mean `{near[0]}`?" if near else "")
        return f"watch.toml: {where}unknown {kind} `{key}` is ignored{hint}"

    found = []
    for table, rows in cfg.items():
        if table not in FIELDS:
            found.append(message("", table, FIELDS, "entry"))
            continue
        for row in rows if isinstance(rows, list) else [rows]:
            if not isinstance(row, dict):
                continue
            owner = row.get("name") or row.get("what") or row.get("host")
            where = f"{header(table)}{f' {owner}' if owner else ''}: "
            found += [message(where, key, FIELDS[table], "field")
                      for key in row if key not in FIELDS[table]]
    return found


def patterns(w):
    """Python regexes in priority order: a line counts for the first kind it matches."""
    pats = {"fail": w.get("fail"), "done": w.get("done"),
            "errors": w.get("errors", DEFAULT_ERRORS), "progress": w.get("progress"),
            "count": w.get("count")}
    return {k: v for k, v in pats.items() if v}


class Evaluator:
    """Each condition reports once, then stays latched until it clears."""

    def __init__(self, cfg, state, now=None):
        self.cfg, self.st, self.s = cfg, state, cfg["settings"]
        self.now = now or time.time()
        self.events, self.soft, self.status = [], [], {}
        self.rearmed, self.stale = {}, {}
        state.setdefault("jobs", {})
        state.setdefault("hosts", {})
        state.setdefault("fired", {})
        state.setdefault("latched", [])

    def latch(self, key, msg, active):
        latched = self.st["latched"]
        if active and key not in latched:
            latched.append(key)
            self.events.append(msg)
        elif not active and key in latched:
            latched.remove(key)

    def held(self, since, key, active, minutes):
        """True once `active` has held continuously for `minutes`; `since` stores the starts."""
        if not active:
            since.pop(key, None)
            return False
        since.setdefault(key, self.now)
        return self.now - since[key] >= minutes * 60

    def host_result(self, host, ok):
        h = self.st["hosts"].setdefault(host, {})
        h["fails"] = 0 if ok else h.get("fails", 0) + 1
        self.latch(f"unreachable:{host}", f"{host} unreachable x{h['fails']}",
                   h["fails"] >= self.s["unreachable_after"])

    def job(self, w, r, host_gpu):
        """Evaluate one job; returns its CPU use in cores (None when unknown)."""
        name = w["name"]
        js = self.st["jobs"].setdefault(wid(w), {})
        self._rearm(w, r, js)
        self._lines(w, r, js)
        if "files" in r:
            self.latch(f"missing:{name}", f"{name}: no log matches {w.get('log')}", "missing" in r)
            js["offs"] = r["files"]
        js.update({k: r[k] for k in ("paths", "heads") if k in r})
        finished = js.get("done", False)
        if finished:
            self._stale(w, r, js)
        for kind, up in r.get("alive", {}).items():
            self.latch(f"{kind}:{name}", f"{name}: {kind} {w[kind]} gone", not up and not finished)
        cores = r.get("cores")
        on_gpu = True if w.get("gpu") == "host" else r.get("on_gpu")
        gpu = None if on_gpu is False else host_gpu
        load = " ".join(filter(None, [f"cpu {cores:.1f}" if cores is not None else "",
                                      f"gpu {gpu}%" if gpu is not None else ""]))
        if finished:
            for kind in RUNNING_ONLY:
                self.latch(f"{kind}:{name}", "", False)
        else:
            busy = (cores or 0) >= self.s["busy_cores"] or (gpu or 0) >= BUSY_GPU
            self._silence(w, r, js, load, busy)
            self._progress(w, js)
            self._projection(w, r, js)
            alive = r.get("alive", {})
            idle = bool(alive) and all(alive.values()) and cores is not None \
                and cores < self.s["idle_cores"] and (gpu or 0) < BUSY_GPU
            self.latch(f"idle:{name}", f"{name}: alive but idle {self.s['job_idle_min']}m+ ({load})",
                       self.held(js.setdefault("since", {}), "idle", idle, self.s["job_idle_min"]))
            eta = parse_time(w.get("eta"))
            self.latch(f"overdue:{name}", f"{name}: overdue (eta {w.get('eta')})",
                       bool(eta) and self.now > eta + self.s["overdue_grace_min"] * 60)
        self._inbox(w, r.get("inbox"))
        prog = js.get("prog")
        self.status[name] = " ".join(filter(None, [
            "done" if finished else "ok", load,
            f"(re-armed: {self.rearmed[name]})" if name in self.rearmed else "",
            pace_text(js), prog[0][-40:].strip() if prog else ""]))
        return cores

    def _inbox(self, w, files):
        """Reports the files that weren't in the folder's last listing, or had another mtime there.
        Not by age: a file copied with its old time (`rsync -a`, `cp -p`) or moved in is new too.
        Only the first listing has nothing to compare with and goes by the files' times."""
        if files is None:  # not read: the next listing is compared with the last good one
            return
        box = self.st["inboxes"][inbox_key(w)]
        old = box.get("files")
        if old is None:
            new = sorted(n for n, t in files.items() if t > box["since"])
        else:
            new = sorted(n for n, t in files.items() if old.get(n) != t)
        if files or not old:  # an empty folder may be a mount that is away: keep what was there
            self.st["inboxes"][inbox_key(w)] = {"files": files}
        if new:
            more = f" (+{len(new) - 6} more)" if len(new) > 6 else ""
            self.soft.append(f"{w['name']} new: {' '.join(new[:6])}{more}")

    def _rearm(self, w, r, js):
        """A finished job that is evidently running again is watched again, so its next done
        line is reported: a log file rewritten in place, or a tmux session that is not the one
        seen when done was recorded. A log file replaced at its path counts too, unless this
        poll shows the recorded done line again (a file rewritten whole, not a restart). Times
        from the job's host are compared with that host's clock only."""
        if not js.get("done"):
            return
        created = r.get("tmux_created")
        for k, v in (("done_at", self.now), ("done_host", r.get("now", self.now)),
                     ("done_tmux", created), ("done_mtime", r.get("mtime"))):
            js.setdefault(k, v)  # done recorded by an older version: from now on
        why = [f"{p} rewritten" for p in r.get("truncated", [])[:1]]
        seen = js["done_tmux"]
        if created and created != seen and (seen or created > js["done_host"]):
            why.append(f"tmux {w['tmux']} recreated")
        if not why and js.get("done_line") not in r.get("done", []):
            why = [f"{p} replaced" for p in r.get("replaced", [])[:1]]
        if why:
            for k in DONE_KEYS:
                js.pop(k, None)
            self.rearmed[w["name"]] = ", ".join(why)

    def _stale(self, w, r, js):
        """Signs that a job marked done runs again, for `tick check` (a missed re-arm): its
        tmux session is newer than the done time, or its log was written well after it."""
        created, signs = r.get("tmux_created"), []
        if created and created > js["done_host"]:
            signs.append(f"tmux {w['tmux']} newer than that")
        last = js["done_mtime"]
        if last and r.get("mtime", 0) > last + TRAILING_S:
            signs.append(f"its log was written {span(r['mtime'] - last)} after the done line")
        if signs:
            self.stale[w["name"]] = f"marked done at {hhmm(js['done_at'])}, but {' and '.join(signs)}"

    def _lines(self, w, r, js):
        name = w["name"]
        self.latch(f"badpattern:{name}", f"{name}: bad pattern ({r.get('bad')})", "bad" in r)
        created = r.get("tmux_created")
        if js.get("failed") and (r.get("truncated") or r.get("replaced") or (
                created and created != js.get("failed_tmux"))):  # restarted after the failure
            js.pop("failed")
            js.pop("failed_tmux", None)
        for line in r.get("fail", []):
            self.events.append(f"{name} FAIL: {line[:160]}")
            js.update(failed=line[:160], failed_tmux=created)
        if r.get("done") and not js.get("done"):
            js.update(done=True, done_at=self.now, done_host=r.get("now", self.now),
                      done_tmux=r.get("tmux_created"), done_mtime=r.get("mtime"),
                      done_line=r["done"][0])
            self.events.append(f"{name} done: {r['done'][0][:160]}")
        if r.get("nerrors"):
            more = f" (+{r['nerrors'] - 1} more)" if r["nerrors"] > 1 else ""
            self.soft.append(f"{name} error lines: {r['errors'][0][:160]}{more}")
        if r.get("progress"):
            js["prog"] = [r["progress"], self.now]
        if r.get("skipped"):
            self.soft.append(f"{name}: skipped {r['skipped'] >> 20} MB of log unread")

    def learned(self, js, key, last, floor_min):
        """How long since `last`, and the alarm limit: max(floor, stall_factor x the longest
        normal gap), capped. A gap past the limit counts as a hang and is not learned, unless
        the next gap is long too (a slow cadence, which then wakes the session twice, not
        forever). Gaps spanning time when no tick was polling are not learned."""
        g = js.setdefault(key, {})
        gaps = g.setdefault("gaps", [])
        limit = min(max(floor_min * 60, self.s["stall_factor"] * max(gaps, default=0)),
                    self.s["stall_max_min"] * 60)
        prev = g.get("last")
        if prev is not None and last > prev and self.now - g.get("seen", 0) <= 3 * self.s["poll_s"]:
            gap, long = last - prev, last - prev >= limit
            if not long or g.get("long"):
                g["gaps"] = (gaps + [gap])[-GAPS_KEPT:]
                long = False
            g["long"] = long
        g["last"] = max(last, prev or 0)
        g["seen"] = self.now
        return self.now - g["last"], limit

    def _silence(self, w, r, js, load, busy):
        name = w["name"]
        last = max(r.get("mtime", 0), r.get("act", 0))
        floor = w.get("stall_min", self.s["stall_min"])
        if not last or not floor:
            return
        quiet, limit = self.learned(js, "silence", last, floor)
        verdict = " ".join(filter(None, [load, "still busy: hung?" if busy else "and idle"]))
        self.latch(f"stalled:{name}",
                   f"{name}: no output {span(quiet)} (limit {span(limit)}), {verdict}",
                   quiet >= limit)

    def _progress(self, w, js):
        """Progress lines mark finished work, so a heartbeat line can't hide a hang."""
        name = w["name"]
        floor = w["progress_min"] if "progress_min" in w else \
            w.get("stall_min") or self.s["stall_min"]
        if not (w.get("progress") and floor):
            return
        prog = js.setdefault("prog", ["", self.now])
        quiet, limit = self.learned(js, "progress", prog[1], floor)
        self.latch(f"noprogress:{name}",
                   f"{name}: no progress {span(quiet)} (limit {span(limit)}, "
                   f"last: {prog[0][:80] or 'none yet'})", quiet >= limit)

    def _projection(self, w, r, js):
        """Finish time from the pace of the done/total count over the last eta_window_h,
        counted from now, so a count that stopped moving pushes it later."""
        name, c, key = w["name"], r.get("count"), f"late:{w['name']}"
        if not w.get("count"):
            js.pop("pace", None)
            self.latch(key, "", False)
            return
        pace = js.setdefault("pace", {"samples": []})
        s = pace["samples"]
        if c:
            if s and c[0] < s[-1][1]:
                s.clear()
            s.append([self.now, c[0], c[1]])
            while len(s) > 2 and s[1][0] <= self.now - self.s["eta_window_h"] * 3600:
                s.pop(0)
        pace["at"] = pace["per_h"] = None
        if len(s) > 1:
            (t0, d0, _), (t1, d1, total) = s[0], s[-1]
            total = pace["total"] = w.get("count_total", total)
            if t1 - t0 >= MIN_PACE_S and d1 > d0:
                rate = (d1 - d0) / (t1 - t0)
                pace["at"], pace["per_h"] = self.now + max(0, total - d1) / rate, rate * 3600
        eta, at = parse_time(w.get("eta")), pace["at"]
        late = False
        if eta and at:
            grace = self.s["overdue_grace_min"] * 60
            margin = grace if key in self.st["latched"] else max(grace, LATE_MARGIN * (at - self.now))
            late = at > eta + margin
        self.latch(key, f"{name}: projected to finish {when(at) if at else '?'}, after eta "
                        f"{w.get('eta')} ({pace_text(js)}): re-estimate", late)

    def gpus(self, host, rule, utils, busy_jobs):
        """A GPU is idle when below idle_below while no job on the host is busy on the CPU;
        past idle_max_min it alarms anyway, since a CPU phase that long is worth a look."""
        since = self.st["hosts"].setdefault(host, {}).setdefault("since", {})
        below = rule.get("idle_below", 10)
        for idx, util in utils:
            key = f"{host}#{idx}"
            low = util < below
            free = self.held(since, f"free{idx}", low and not busy_jobs, rule.get("idle_min", 15))
            long = self.held(since, f"low{idx}", low, rule.get("idle_max_min", 90))
            why = f"while {', '.join(busy_jobs)} on CPU" if busy_jobs else "no job busy"
            self.latch(f"gpuidle:{key}", f"gpu {key} idle ({util}%, {why})", free or long)

    def dues(self, dues):
        for d in dues:
            at, key = parse_time(d["at"]), f"{d['at']}|{d['what']}"
            if at and at <= self.now and key not in self.st["fired"]:
                self.st["fired"][key] = self.now
                self.events.append(f"due {d['at'][-5:]}: {d['what']}")

    def projected(self, w):
        return self.st["jobs"].get(wid(w), {}).get("pace", {}).get("at")

    def next_expected(self):
        times = [(parse_time(d["at"]), d["what"]) for d in self.cfg.get("due", [])
                 if f"{d['at']}|{d['what']}" not in self.st["fired"]]
        for w in self.cfg.get("watch", []):
            if self.st["jobs"].get(wid(w), {}).get("done"):
                continue
            if w.get("eta"):
                times.append((parse_time(w["eta"]), f"{w['name']} eta"))
            elif self.projected(w):
                times.append((self.projected(w), f"{w['name']} projected"))
        future = sorted((t, what) for t, what in times if t and t > self.now)
        return future[0] if future else (None, None)
