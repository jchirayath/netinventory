"""The household's plumbing, for the Status page: is the internet up, which
code runs, the nightly backups, and trimming old flaps out of events.csv.

Pure stdlib. Files: internet.json (written by the scanning copy's watch and
pushed to the others), backups/netinv-YYYY-MM-DD.tar.gz (on each copy that
makes them).
"""
import datetime as dt
import io
import json
import os
import re
import socket
import subprocess
import tarfile
import time
import urllib.request

import store

# --------------------------------------------------------------------------- #
# internet: up or down, outages, a rough speed now and then
# --------------------------------------------------------------------------- #
# Three unrelated anycast resolvers on 443: the internet is down only when
# none of them answers, so one provider's bad day isn't an outage.
PROBES = (("1.1.1.1", 443), ("8.8.8.8", 443), ("9.9.9.9", 443))
KEEP_DAYS = 90


def _iso(t):
    return t.replace(microsecond=0).isoformat(timespec="seconds")


def _parse(s):
    try:
        return dt.datetime.fromisoformat(s) if s else None
    except (TypeError, ValueError):
        return None


def check_internet(probes=PROBES, timeout=3.0):
    """True if any probe accepts a TCP connection."""
    for host, port in probes:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(path, d):
    store.write_text(path, json.dumps(d, indent=1, sort_keys=True))


def record_internet(path, up, now=None):
    """One check. Returns None, or the outage that just ended as
    (start, end) when the internet came back, or ('down', start) when it
    just went down."""
    now = (now or dt.datetime.now()).replace(microsecond=0)
    d = load_json(path)
    was = d.get("up")
    d["checked"] = _iso(now)
    out = d.setdefault("outages", [])
    change = None
    if was is None or bool(was) != bool(up):
        d["up"], d["since"] = bool(up), _iso(now)
        if not up:
            out.append([_iso(now), None])
            change = ("down", _iso(now))
        elif out and out[-1][1] is None:
            out[-1][1] = _iso(now)
            change = tuple(out[-1])
    d["outages"] = [o for o in out if (o[1] or o[0]) >= _iso(now - dt.timedelta(days=KEEP_DAYS))]
    _save(path, d)
    return change


def measure_speed(url, timeout=60):
    """Download url once; Mbit/s, or None if it failed."""
    t0 = time.monotonic()
    n = 0
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "netinventory"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            while chunk := r.read(65536):
                n += len(chunk)
    except (OSError, ValueError):
        return None
    secs = time.monotonic() - t0
    return round(n * 8 / secs / 1e6, 1) if secs > 0 and n > 100_000 else None


def record_speed(path, mbps, now=None):
    now = (now or dt.datetime.now()).replace(microsecond=0)
    d = load_json(path)
    cut = _iso(now - dt.timedelta(days=KEEP_DAYS))
    d["speed"] = [s for s in d.get("speed", []) if s[0] >= cut] + [[_iso(now), mbps]]
    _save(path, d)


def internet_summary(path, now=None, days=7):
    """For the page: up now and since when, the outages of the last `days`
    days with their minutes, the share of that time it was up, and the
    speed readings."""
    now = (now or dt.datetime.now()).replace(microsecond=0)
    d = load_json(path)
    start = now - dt.timedelta(days=days)
    outs, down = [], 0.0
    for a, b in d.get("outages", []):
        ta, tb = _parse(a), _parse(b) or now
        if not ta or tb < start:
            continue
        mins = (tb - max(ta, start)).total_seconds() / 60
        down += mins
        outs.append({"start": a, "end": b, "minutes": round((tb - ta).total_seconds() / 60)})
    speed = [s for s in d.get("speed", []) if s[0] >= _iso(start)]
    return {"known": "up" in d, "up": d.get("up"), "since": d.get("since"),
            "checked": d.get("checked"), "days": days, "outages": outs[::-1],
            "down_minutes": round(down),
            "uptime_pct": round(100 - down * 100 / (days * 24 * 60), 2) if "up" in d else None,
            "speed": speed, "speed_last": speed[-1] if speed else None}


# --------------------------------------------------------------------------- #
# code version: which commit this copy runs, and whether main has moved on
# --------------------------------------------------------------------------- #
def code_version(here):
    """The short commit this code is: git when it's a checkout, else the
    VERSION file `git archive` fills in (export-subst), else ''."""
    try:
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=here,
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        with open(os.path.join(here, "VERSION"), encoding="utf-8") as f:
            v = f.read().strip()
        return "" if v.startswith("$Format") else v
    except OSError:
        return ""


def code_check(here, running, branch="main"):
    """(ok, message) for the running code against the remote's branch.
    Fetches quietly; a fetch that fails says so instead of guessing."""
    def git(*a, timeout=30):
        r = subprocess.run(["git", *a], cwd=here, capture_output=True, text=True, timeout=timeout)
        if r.returncode:
            raise RuntimeError((r.stderr or r.stdout).strip().splitlines()[-1:] or ["git failed"])
        return r.stdout.strip()
    try:
        git("fetch", "-q", "origin", branch, timeout=60)
        latest = git("rev-parse", "--short", f"origin/{branch}")
        on_disk = git("rev-parse", "--short", "HEAD")
        behind = int(git("rev-list", "--count", f"{running}..origin/{branch}") or 0) if running else 0
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as e:
        msg = e.args[0][0] if isinstance(e, RuntimeError) and e.args and e.args[0] else str(e)
        return False, f"couldn't check for updates: {msg}"
    if behind == 0:
        return True, f"runs {running}, the latest on {branch}"
    if on_disk != running:
        return False, (f"runs {running} but {on_disk} is checked out: restart the jobs "
                       "(./scan-jobs.sh update)")
    return False, (f"runs {running}, {behind} change(s) behind {branch} ({latest}): "
                   "run ./scan-jobs.sh update")


# --------------------------------------------------------------------------- #
# backups: one dated archive a day of the household's own files
# --------------------------------------------------------------------------- #
_NAME = re.compile(r"^netinv-(\d{4}-\d\d-\d\d)\.tar\.gz$")


def make_backup(data_dir, dest, files, today=None, keep_days=30):
    """dest/netinv-<today>.tar.gz of the given file names in data_dir (those
    that exist), replacing today's; deletes archives older than keep_days.
    Returns (path, names) or (None, []) when there was nothing to keep."""
    today = today or dt.date.today()
    names = sorted(n for n in files if os.path.isfile(os.path.join(data_dir, n)))
    if not names:
        return None, []
    os.makedirs(dest, mode=0o700, exist_ok=True)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for n in names:
            tar.add(os.path.join(data_dir, n), arcname=n)
    path = os.path.join(dest, f"netinv-{today.isoformat()}.tar.gz")
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(buf.getvalue())
    os.chmod(tmp, 0o600)                 # the household's names and history
    os.replace(tmp, path)
    cut = today - dt.timedelta(days=keep_days)
    for b in list_backups(dest):
        if dt.date.fromisoformat(b["date"]) < cut:
            os.unlink(os.path.join(dest, b["file"]))
    return path, names


def list_backups(dest):
    """[{date, file, bytes}], newest first."""
    try:
        files = os.listdir(dest)
    except OSError:
        return []
    out = []
    for f in files:
        m = _NAME.match(f)
        if m:
            out.append({"date": m.group(1), "file": f,
                        "bytes": os.path.getsize(os.path.join(dest, f))})
    return sorted(out, key=lambda b: b["date"], reverse=True)


def backup_contents(dest, date):
    with tarfile.open(os.path.join(dest, f"netinv-{date}.tar.gz")) as tar:
        return sorted(m.name for m in tar.getmembers() if m.isfile())


def restore(data_dir, dest, date, allowed, only=None, today=None):
    """Put the files of the backup from `date` back into data_dir, after
    backing up what's there now (as today's archive). Only names in
    `allowed` (and in `only`, if given) are written, so an archive can't
    reach outside the data files. Returns the names restored."""
    if not re.fullmatch(r"\d{4}-\d\d-\d\d", date or ""):
        raise ValueError("date must be YYYY-MM-DD")
    src = os.path.join(dest, f"netinv-{date}.tar.gz")
    if not os.path.isfile(src):
        raise FileNotFoundError(f"no backup from {date} in {dest}")
    want = set(allowed) & (set(only) if only else set(allowed))
    with tarfile.open(src) as tar:
        members = {m.name: m for m in tar.getmembers() if m.isfile() and m.name in want}
        if only and set(only) - set(members):
            raise ValueError("not in that backup: " + ", ".join(sorted(set(only) - set(members))))
        data = {n: tar.extractfile(m).read() for n, m in members.items()}
    if date != (today or dt.date.today()).isoformat():
        make_backup(data_dir, dest, allowed, today=today, keep_days=10_000)
    for n, b in data.items():
        store.write_text(os.path.join(data_dir, n), b.decode("utf-8"))
    return sorted(data)


# --------------------------------------------------------------------------- #
# events.csv: old flaps (gone and back within minutes) say nothing
# --------------------------------------------------------------------------- #
UP = ("join", "back", "online")
DOWN = ("leave", "offline")


def compact_flaps(rows, before, gap_min=15):
    """rows: events.csv data rows ([Timestamp, Event, MAC, ...]). For events
    before `before` (a datetime), drop each leave/offline that the same MAC
    undid with a back/online within gap_min minutes, and that back too, so a
    device that blinks all day keeps its real online periods (to gap_min)
    without thousands of lines. Newer rows are untouched. Returns the kept
    rows in their original order."""
    cut = before.isoformat(timespec="seconds")
    by_mac = {}
    for i, r in enumerate(rows):
        if len(r) > 2 and r[0][:19] < cut:
            by_mac.setdefault(r[2], []).append(i)
    drop = set()
    for idx in by_mac.values():
        idx.sort(key=lambda i: rows[i][0])
        for a, b in zip(idx, idx[1:]):
            if a in drop or rows[a][1] not in DOWN or rows[b][1] not in UP[1:]:
                continue
            ta, tb = _parse(rows[a][0][:19]), _parse(rows[b][0][:19])
            if ta and tb and (tb - ta).total_seconds() <= gap_min * 60:
                drop.update((a, b))
    return [r for i, r in enumerate(rows) if i not in drop]
