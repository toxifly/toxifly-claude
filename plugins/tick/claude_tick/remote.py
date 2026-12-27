"""Runs on the watched host (sent over ssh as source, stdlib only): one JSON line out.

Input (appended by probe.py as `main(<spec>)`):
  {"sample_s": 2, "jobs": {id: {"log": glob, "offs": {file id: offset} or null,
   "heads": {file id: [n, hash of first n bytes]}, "paths": {path: file id},
   "pats": {kind: regex}, "activity", "tmux", "pgrep", "inbox"}}}
`offs` null means the first poll: every file is a baseline (only the newest one's tail is read,
for the current progress and count). Later, files not in `offs` are new and read in full.
Out: per job `now` (this host's clock), the log hits, `files` (new offsets), `paths` and `heads`
(for the next poll), `truncated` and `replaced` (below), `alive`, `tmux_created` (the tmux
session's creation time), `cores`, `inbox` ({name: mtime} of its files).
"""
import glob
import hashlib
import json
import os
import re
import stat
import subprocess
import time

MAX_SCAN = 64 << 20
MAX_FILES = 200
SEED_TAIL = 1 << 20
HEAD = 256
KEEP = {"fail": 20, "done": 5, "errors": 3}


def sh(*cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0


def compile_pats(pats):
    rx = {k: re.compile(p) for k, p in pats.items() if p}
    if "count" in rx and rx["count"].groups < 2:
        raise re.error("count needs two groups: (done) and (total)")
    return rx


def match(line, rx, hits):
    """fail, done and errors are exclusive (the first that matches); progress and count
    are read from every line."""
    for kind in KEEP:
        if kind in rx and rx[kind].search(line):
            hits["nerrors"] += kind == "errors"
            if len(hits[kind]) < KEEP[kind]:
                hits[kind].append(line)
            break
    if "progress" in rx and rx["progress"].search(line):
        hits["progress"] = line
    m = rx["count"].search(line) if "count" in rx else None
    if m:
        try:
            hits["count"] = [int(m.group(1)), int(m.group(2))]
        except (TypeError, ValueError):
            pass


def read(path, off, rx, hits):
    """Match complete lines after `off`; return the offset after the last one."""
    with open(path, "rb") as f:
        f.seek(off)
        for raw in f:
            if not raw.endswith(b"\n"):
                break
            off += len(raw)
            match(raw.decode(errors="replace").rstrip(), rx, hits)
    return off


def head(path, n):
    with open(path, "rb") as f:
        return hashlib.sha1(f.read(n)).hexdigest()[:16]


def changed(path, size, was):
    """True when the file no longer starts with the bytes hashed in `was` ([n, hash])."""
    return bool(was) and (size < was[0] or head(path, was[0]) != was[1])


def scan_logs(pattern, offs, pats, heads=None, paths=None):
    """Offsets are keyed by file identity (device:inode), so a rotated file keeps its place
    and a new file at an old path is read from the start. Files are read oldest first, so
    the newest progress and count win; the newest get the read budget.
    A known file that shrank below its offset or whose first bytes changed was rewritten in
    place (`truncated`) and is read from the start. A new file at a path whose old file is gone
    `replaced` it when it is shorter than the old offset or starts differently; a renamed old
    file (rotation) or a whole rewrite that keeps the start is neither."""
    heads, paths = heads or {}, paths or {}
    files = []
    for p in glob.glob(pattern, recursive=True):
        try:
            s = os.stat(p)
        except OSError:
            continue
        if stat.S_ISREG(s.st_mode):
            files.append((s.st_mtime, p, f"{s.st_dev}:{s.st_ino}", s.st_size))
    files = sorted(files)[-MAX_FILES:]
    if not files:
        return {"missing": True, "files": offs or {}}
    out = {"mtime": files[-1][0], "files": {}, "paths": {p: fid for _, p, fid, _ in files},
           "heads": {}, "truncated": [], "replaced": []}
    present = set(out["paths"].values())
    for _, p, fid, size in files:
        try:
            out["heads"][fid] = [min(HEAD, size), head(p, min(HEAD, size))]
            prev = paths.get(p)
            if offs is not None and fid in offs and (offs[fid] > size or changed(p, size, heads.get(fid))):
                out["truncated"].append(p)
            elif offs and prev and prev != fid and prev not in present and (
                    size < offs.get(prev, 0) or changed(p, size, heads.get(prev))):
                out["replaced"].append(p)
        except OSError:
            continue
    try:
        rx = compile_pats(pats)
    except re.error as e:
        return {**out, "files": offs, "bad": str(e)}
    hits = {k: [] for k in KEEP}
    hits.update(nerrors=0, progress=None, count=None, skipped=0)
    start, budget = {}, MAX_SCAN
    for _, p, fid, size in reversed(files):
        off = None if offs is None else offs.get(fid, 0)
        if off is not None:
            if p in out["truncated"]:
                off = 0
            if size - off > budget:
                hits["skipped"] += size - off - budget
                off = size - budget
            budget -= size - off
        start[fid] = off
    seed = {k: rx[k] for k in ("progress", "count") if k in rx}
    for _, p, fid, size in files:
        try:
            if start[fid] is not None:
                out["files"][fid] = read(p, start[fid], rx, hits)
                continue
            if seed and fid == files[-1][2]:
                read(p, max(0, size - SEED_TAIL), seed, hits)
            out["files"][fid] = size
        except OSError:
            continue
    return {**out, **hits}


def proc_table():
    kids, cpu = {}, {}
    hz = os.sysconf("SC_CLK_TCK")
    for p in os.listdir("/proc"):
        if not p.isdigit():
            continue
        try:
            with open(f"/proc/{p}/stat") as f:
                s = f.read()
        except OSError:
            continue
        fields = s[s.rfind(")") + 2:].split()
        kids.setdefault(int(fields[1]), []).append(int(p))
        cpu[int(p)] = sum(map(int, fields[11:15])) / hz  # utime stime cutime cstime
    return kids, cpu


def tree(roots, kids):
    seen, todo = set(), list(roots)
    while todo:
        p = todo.pop()
        if p not in seen:
            seen.add(p)
            todo += kids.get(p, [])
    return seen


def roots(job):
    """Root pids, alive flags for tmux/pgrep, and when the tmux session was created."""
    pids, alive, created = [], {}, None
    if job.get("tmux"):
        rows = [line.split() for line in sh("tmux", "list-panes", "-s", "-t", "=" + job["tmux"], "-F",
                                            "#{pane_pid} #{session_created}").splitlines()]
        found = [r[0] for r in rows if r]
        alive["tmux"] = bool(found)
        pids += found
        stamps = [int(r[1]) for r in rows if len(r) > 1 and r[1].isdigit()]
        created = max(stamps, default=None)
    if job.get("pgrep"):
        found = sh("pgrep", "-x", job["pgrep"]).split()
        alive["pgrep"] = bool(found)
        pids += found
    return [int(p) for p in pids if p.isdigit()], alive, created


def gpus():
    utils = []
    for line in sh("nvidia-smi", "--query-gpu=index,utilization.gpu",
                   "--format=csv,noheader,nounits").splitlines():
        idx, _, util = line.partition(",")
        if util.strip().isdigit():
            utils.append([idx.strip(), int(util)])
    raw = sh("nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader").split()
    pids = {int(x) for x in raw if x.isdigit()}
    known = not raw or bool(pids)  # "[N/A]" and the like: pids hidden, can't attribute
    return utils, pids, known


def listing(folder):
    """{name: mtime} of the files in `folder`; None when it can't be read."""
    out = {}
    try:
        with os.scandir(folder) as entries:
            for e in entries:
                try:
                    if e.is_file():
                        out[e.name] = e.stat().st_mtime
                except OSError:  # gone since it was listed
                    pass
    except OSError:
        return None
    return out


def main(spec):
    jobs, res = spec["jobs"], {}
    utils, gpu_pids, pids_known = gpus()
    kids, cpu0 = proc_table()
    trees = {}
    for i, job in jobs.items():
        r = res[i] = {"now": time.time()}
        if job.get("log"):
            r.update(scan_logs(job["log"], job.get("offs"), job.get("pats", {}),
                               job.get("heads"), job.get("paths")))
        if job.get("activity"):
            r["act"] = max(map(mtime, glob.glob(job["activity"], recursive=True)), default=0)
        if job.get("inbox"):
            r["inbox"] = listing(job["inbox"])
        if job.get("tmux") or job.get("pgrep"):
            pids, r["alive"], created = roots(job)
            if created:
                r["tmux_created"] = created
            if pids:
                trees[i] = tree(pids, kids)
                r["on_gpu"] = bool(trees[i] & gpu_pids) if pids_known else None
    if trees:
        dt = spec.get("sample_s", 2)
        time.sleep(dt)
        _, cpu1 = proc_table()
        for i, members in trees.items():
            used = sum(cpu1[p] - cpu0[p] for p in members if p in cpu0 and p in cpu1)
            res[i]["cores"] = round(max(0.0, used / dt), 2)
    print(json.dumps({"gpu": utils, "jobs": res}))
