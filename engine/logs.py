"""What the commands say: to the person typing, or to a log file.

The long-running commands (watch, serve, agent, sources-run) call service().
From then on a problem is a dated WARN line to grep for, a thread that dies
says so, and chatter that is the same at every scan is left out. Everywhere
else the same calls are plain prints. netinv.py runs as __main__, so modules
it imports can't import its log(); they use this one.
"""
import datetime as dt
import os
import subprocess
import sys
import threading
import traceback

_SERVICE = [False]


def service(on=True):
    """This process runs for days and its output is a log file."""
    _SERVICE[0] = on
    threading.excepthook = _thread_died if on else threading.__excepthook__


def in_service():
    return _SERVICE[0]


def line(msg, level="INFO"):
    print(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {level:<5} {msg.strip()}", flush=True)


def problem(msg):
    """Something failed and the command goes on without it."""
    if _SERVICE[0]:
        line(" ".join(msg.split()), "WARN")
    else:
        print(f"  ! {msg}")


def note(msg):
    """Progress worth seeing at a terminal; the same every time in a log."""
    if not _SERVICE[0]:
        print(f"  {msg}")


def why(e):
    """An exception on one line, with the last places it went through:
    "KeyError: 'room' (netinv.py:9450 payload < netinv.py:9760 _do_get)"."""
    at = [f"{os.path.basename(f.filename)}:{f.lineno} {f.name}"
          for f in traceback.extract_tb(e.__traceback__)[-3:][::-1]]
    if isinstance(e, subprocess.SubprocessError) and getattr(e, "cmd", None):
        # its own text is the whole command line, which can hold a password
        cmd = e.cmd if isinstance(e.cmd, str) else str(e.cmd[0])
        how = getattr(e, "returncode", None)
        said = f"{os.path.basename(cmd.split()[0])} " + (
            "timed out" if how is None else f"ended with status {how}")
    else:
        said = str(e)
    text = " ".join(f"{type(e).__name__}: {said}".split())[:300]
    return text + (f" ({' < '.join(at)})" if at else "")


def _thread_died(a):
    if a.exc_type is SystemExit:
        return
    line(f"{a.thread.name if a.thread else 'a thread'} died: {why(a.exc_value)}", "ERROR")
    sys.stdout.flush()
