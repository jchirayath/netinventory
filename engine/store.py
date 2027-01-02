"""Reading and writing the data files, in one place.

Every write goes to a temporary file beside the target, is flushed to disk,
and is renamed over it. A crash, a restart or a power cut mid-write leaves
the old file whole, and another process reading at the same moment (on the
Pi, the agent reads while serve writes) never sees half a file. That matters
beyond the one file: sync would read a truncated file as rows deleted on
this side and delete them on the other copies too.

The CSVs are ';'-separated UTF-8 with a header row. Standard library only."""
import csv
import functools
import io
import os
import threading

# Held around a read-change-write of a data file that more than one thread of
# a process does (the watch syncs while it scans), so neither undoes the other.
LOCK = threading.RLock()


def locked(fn):
    """A function that holds LOCK: only for quick ones (no network in it)."""
    @functools.wraps(fn)
    def run(*a, **kw):
        with LOCK:
            return fn(*a, **kw)
    return run


def write_text(path, text, mode=None):
    """Replace path with text atomically; mode (e.g. 0o600) for secrets.
    Without one, the file keeps the permissions it had."""
    tmp = f"{path}.tmp{os.getpid()}-{threading.get_ident()}"
    if mode is None:
        try:
            mode = os.stat(path).st_mode & 0o777
        except OSError:
            pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode if mode is not None else 0o644)
    try:
        with open(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def rows_text(fields, rows):
    """The CSV text for rows (dicts; missing fields are blank, extras dropped)."""
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=fields, delimiter=";", lineterminator="\r\n")
    w.writeheader()
    w.writerows({k: r.get(k, "") for k in fields} for r in rows)
    return out.getvalue()


def write_rows(path, fields, rows):
    write_text(path, rows_text(fields, rows))


def csv_reader(text):
    """A DictReader over a data file's text. A spreadsheet that saved it may
    have put a byte-order mark in front (the first column would then read as
    empty in every row) or used ',' or a tab between the columns."""
    text = text.removeprefix("\ufeff")
    first = text.split("\n", 1)[0]
    sep = next((s for s in ";,\t" if s in first), ";")
    return csv.DictReader(io.StringIO(text, newline=""), delimiter=sep)


def read_table(path, need=()):
    """csv_reader over the file at path. ValueError if it has a header without
    the columns in need: read as it is, every row would look blank, and the
    next save (and sync) would make that true."""
    with open(path, newline="", encoding="utf-8") as f:
        rd = csv_reader(f.read())
    missing = [c for c in need if rd.fieldnames and c not in rd.fieldnames]
    if missing:
        raise ValueError(f"{path}: no {' or '.join(missing)} column in its first line; "
                         "left as it is (was it saved by another program?)")
    return rd


def read_rows(path, fields):
    """Rows of a CSV as dicts with exactly these fields, stripped; [] if absent."""
    if not os.path.exists(path):
        return []
    rd = read_table(path)
    if rd.fieldnames and not set(rd.fieldnames) & set(fields):
        raise ValueError(f"{path}: none of its columns are known; left as it is "
                         "(was it saved by another program?)")
    return [{k: (r.get(k) or "").strip() for k in fields} for r in rd]
