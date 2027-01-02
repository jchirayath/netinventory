#!/usr/bin/env python3
"""
netinv - home network device inventory.

The stable identity of a device is its MAC address (a device may have several -
e.g. wired + Wi-Fi). IP is transient (DHCP) and re-discovered on every run. The
friendly "Device" name is a curated layer you maintain on top.

Master store: devices.csv  (one row per MAC; rows sharing a Device name belong
to the same physical device). You edit the Device and Notes columns; everything
else is refreshed automatically.

Data sources merged on each run, keyed by MAC:
  - the existing export (Documents/DevicesMacs.csv)  [--import-csv]
  - a local scan of this machine's subnet (nmap ping-sweep + ARP + reverse DNS)
  - SSDP/UPnP and mDNS/DNS-SD name discovery  [--no-ssdp / --no-mdns to skip]
  - the Xfinity/Technicolor gateway's connected-devices page  [--router]

Usage:
  netinv.py update [--scan] [--router] [--import-csv PATH]   # gather + merge + report
  netinv.py name "Living Room TV" <mac> [<mac> ...]          # assign MACs to a device
  netinv.py report                                           # rebuild reports from devices.csv
  netinv.py show [name-substring]                            # print current inventory
"""

import argparse
import csv
import datetime as dt
import gzip
import hashlib
import http.cookiejar
import io
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import Counter, OrderedDict

import logs
import store

HERE = os.path.dirname(os.path.abspath(__file__))     # code + read-only assets
# Writable data lives in DATA_DIR (defaults to the code dir, so running from a
# clone is unchanged; an installed copy can point NETINV_HOME elsewhere).
DATA_DIR = os.environ.get("NETINV_HOME") or HERE
os.makedirs(DATA_DIR, exist_ok=True)
MASTER = os.path.join(DATA_DIR, "devices.csv")
REPORT_MD = os.path.join(DATA_DIR, "report.md")
REPORT_BY_DEVICE = os.path.join(DATA_DIR, "report-by-device.csv")
REPORT_XLSX = os.path.join(DATA_DIR, "inventory.xlsx")
HOME_SSIDS_FILE = os.path.join(DATA_DIR, "home_ssids.txt")
WIFI_SCAN_OUT = os.path.join(DATA_DIR, "wifi_scan.csv")
EVENTS_LOG = os.path.join(DATA_DIR, "events.csv")
ROOMS_CSV = os.path.join(DATA_DIR, "rooms.csv")      # docs/home-standard.md
HOME_CSV = os.path.join(DATA_DIR, "home.csv")
APP_ROOMS_CSV = os.path.join(DATA_DIR, "app_rooms.csv")  # written by `home rooms`
TYPES_CSV = os.path.join(DATA_DIR, "types.csv")  # board edits; built-in list until then
APPS_CSV = os.path.join(DATA_DIR, "apps.csv")
MONITORS_CSV = os.path.join(DATA_DIR, "monitors.csv")    # see monitor.py
MONITOR_STATE = os.path.join(DATA_DIR, "monitor_state.json")
# How each data source's last read went (health.py).
SOURCE_HEALTH = os.path.join(DATA_DIR, "source_health.json")
# Wi-Fi signal per device over time, from the scheduled gateway reads.
SIGNAL_HISTORY = os.path.join(DATA_DIR, "signal_history.csv")
SIGNAL_FIELDS = ("Time", "MAC", "RSSI", "Link")
SIGNAL_KEEP_DAYS = 30
# Possible matches someone said are "not the same" (one row per MAC group).
PAIRS_DISMISSED = os.path.join(DATA_DIR, "pairs_dismissed.csv")
# Who owns which devices, for who's home (people.py).
PEOPLE_CSV = os.path.join(DATA_DIR, "people.csv")
# The Status page (status.py): internet up/down and speed, sources a viewer
# asked to check now, Home Assistant's phone trackers, the daily backups.
INTERNET_JSON = os.path.join(DATA_DIR, "internet.json")
REFRESH_REQUESTS = os.path.join(DATA_DIR, "refresh_requests.csv")
REFRESH_FIELDS = ("Source", "Requested", "By")
HA_PRESENCE = os.path.join(DATA_DIR, "ha_presence.json")
# Which sources run (the Sources page, synced) and which are set up (from the scanner)
SOURCES_CSV = os.path.join(DATA_DIR, "sources.csv")
SOURCE_RESULTS = os.path.join(DATA_DIR, "source_results.json")   # found on another copy
NODES_JSON = os.path.join(DATA_DIR, "nodes.json")                  # what each copy can run
sources_mod = __import__("sources")
sources_mod.PATH = SOURCES_CSV          # connectors runs only the sources assigned here
sources_mod.RESULTS = SOURCE_RESULTS
sources_mod.NODES = NODES_JSON
BACKUP_DIR = os.path.join(DATA_DIR, "backups")
BATTERY_LOG = os.path.join(DATA_DIR, "battery_log.csv")         # see battery.py
BATTERY_HISTORY = os.path.join(DATA_DIR, "battery_history.csv")
DEFAULT_IMPORT = os.path.expanduser("~/Documents/DevicesMacs.csv")

def _load_config():
    """Optional INI at $NETINV_CONFIG or ~/.netinv/config, section [netinv]."""
    import configparser
    path = os.environ.get("NETINV_CONFIG", os.path.expanduser("~/.netinv/config"))
    if not os.path.exists(path):
        return {}
    p = configparser.ConfigParser()
    try:
        p.read(path)
        return dict(p.items("netinv")) if p.has_section("netinv") else {}
    except (configparser.Error, OSError):
        return {}


_CONFIG = _load_config()


def _cfg(key, env, default):
    """Resolve a setting: env var wins, then config file, then default."""
    return os.environ.get(env) or _CONFIG.get(key) or default


ROUTER_HOST = _cfg("router_host", "NETINV_ROUTER", "192.168.1.1")
SUBNET = _cfg("subnet", "NETINV_SUBNET", "192.168.1.0/24")
# Cached gateway session (reused across runs to avoid re-login lockouts).
ROUTER_COOKIES = os.path.join(DATA_DIR, "router_cookies.txt")
ROUTER_COOLDOWN_FILE = os.path.join(DATA_DIR, ".router_cooldown")
ROUTER_COOLDOWN_MIN = int(_cfg("router_cooldown_min", "NETINV_ROUTER_COOLDOWN_MIN", "30"))
# A device not seen for this many days is reported as "defunct".
STALE_DAYS = int(_cfg("stale_days", "NETINV_STALE_DAYS", "30"))
# A guest: an unnamed device whose visits all fit inside GUEST_DAYS (a visitor's
# phone over a holiday). It is retired ("defunct") after GUEST_STALE_DAYS away
# instead of STALE_DAYS, so visitors don't pile up as unknowns.
GUEST_DAYS = int(_cfg("guest_days", "NETINV_GUEST_DAYS", "3"))
GUEST_STALE_DAYS = int(_cfg("guest_stale_days", "NETINV_GUEST_STALE_DAYS", "14"))
# Notify when someone arrives or leaves (watch --notify / --email).
PEOPLE_NOTIFY = _cfg("people_notify", "NETINV_PEOPLE_NOTIFY", "no").lower() in ("yes", "1", "true", "on")
# events.csv join-history retention.
EVENTS_RETENTION_DAYS = int(_cfg("events_retention_days",
                                 "NETINV_EVENTS_RETENTION_DAYS", "365"))
# Device monitors (monitor.py): how often to ask the clouds for batteries,
# and an optional dead-man URL (e.g. healthchecks.io) pinged after each pass,
# which mails you itself if this Mac or the watch stops checking in.
MONITOR_CLOUD_EVERY = _cfg("monitor_cloud_every", "NETINV_MONITOR_CLOUD_EVERY", "1h")
HEARTBEAT_URL = _cfg("heartbeat_url", "NETINV_HEARTBEAT_URL", "")
# Track every smart-home battery a cloud reports (auto_track_batteries): 'no'
# leaves new ones to `netinv monitor suggest --apply`.
AUTO_TRACK_BATTERIES = _cfg("auto_track_batteries", "NETINV_AUTO_TRACK_BATTERIES",
                            "yes").lower() in ("yes", "1", "true", "on")
# Another copy to keep in step (sync.py): 'user@pi[:path]' or a directory.
# watch syncs with it every SYNC_EVERY.
SYNC_TARGET = _cfg("sync_target", "NETINV_SYNC_TARGET", "")
SYNC_EVERY = _cfg("sync_every", "NETINV_SYNC_EVERY", "15m")
# watch reads the gateway this often for signal, names and link only (never
# presence: its list marks clients of the pods offline); "0" turns it off.
GATEWAY_EVERY = _cfg("gateway_every", "NETINV_GATEWAY_EVERY", "30m")
# A device that dropped off this many times in 7 days is listed as unreliable.
FLAKY_DROPS = int(_cfg("flaky_drops", "NETINV_FLAKY_DROPS", "10"))
_on = lambda v: str(v).strip().lower() in ("yes", "1", "true", "on")  # noqa: E731
# watch checks the internet every poll, and measures a rough download speed
# this often ("off": never; it fetches SPEED_URL, 25 MB by default). An
# outage of INTERNET_ALERT_MIN minutes or more is emailed once it's over.
INTERNET_CHECK = _on(_cfg("internet_check", "NETINV_INTERNET_CHECK", "yes"))
SPEED_EVERY = _cfg("speed_every", "NETINV_SPEED_EVERY", "6h")
SPEED_URL = _cfg("speed_url", "NETINV_SPEED_URL",
                 "https://speed.cloudflare.com/__down?bytes=25000000")
INTERNET_ALERT_MIN = int(_cfg("internet_alert_min", "NETINV_INTERNET_ALERT_MIN", "10"))
# One backup a day of the household's files, kept this many days.
BACKUP_KEEP_DAYS = int(_cfg("backup_keep_days", "NETINV_BACKUP_KEEP_DAYS", "30"))
# Events older than this lose their flaps (gone and back within 15 minutes).
EVENTS_DETAIL_DAYS = int(_cfg("events_detail_days", "NETINV_EVENTS_DETAIL_DAYS", "30"))
# watch compares the code it runs with origin/main about hourly ("no": never).
CODE_CHECK = _on(_cfg("code_check", "NETINV_CODE_CHECK", "yes"))
# The address people open the dashboard at (e.g. https://net.aspl.net): new
# device emails link straight to the device there.
PUBLIC_URL = _cfg("public_url", "NETINV_PUBLIC_URL", "").rstrip("/")
# Home Assistant's phone trackers (companion app) help say who's home.
HA_PRESENCE_EVERY = _cfg("ha_presence_every", "NETINV_HA_PRESENCE_EVERY", "5m")
# netinventory rooms -> Home Assistant areas (the ha-rooms source); a pass
# with nothing to change is two registry reads and no writes.
HA_ROOMS_EVERY = _cfg("ha_rooms_every", "NETINV_HA_ROOMS_EVERY", "10m")
# ssh identity for the sync target (e.g. ~/.ssh/homehub_ed25519), and whether
# this copy is the scanner whose scan data and monitor state the target shows.
SYNC_KEY = _cfg("sync_key", "NETINV_SYNC_KEY", "")
SYNC_SCANNER = _cfg("sync_scanner", "NETINV_SYNC_SCANNER", "no").strip().lower() in (
    "yes", "true", "1", "on")
# Extra Host names serve answers to, besides localhost, this machine's name and LAN IP.
SERVE_HOSTS = _cfg("serve_hosts", "NETINV_SERVE_HOSTS", "")
# `netinv agent`: this copy (the Pi) connects OUT to a server copy at this URL
# (https://net.aspl.net) and keeps the two in step; nothing connects in.
AGENT_URL = _cfg("agent_url", "NETINV_AGENT_URL", "")
AGENT_EVERY = _cfg("agent_every", "NETINV_AGENT_EVERY", "5m")
# Reverse proxies (addresses or CIDRs) whose X-Forwarded-For names the real
# client, besides loopback: e.g. the Docker network Caddy reaches serve over.
TRUSTED_PROXIES = _cfg("trusted_proxies", "NETINV_TRUSTED_PROXIES", "")
# Who may edit through a sign-in proxy (net.aspl.net: Entra ID through
# oauth2-proxy): the ids of groups, comma-separated, matched against the
# X-Auth-Request-Groups the proxy adds. Believed only from trusted_proxies
# (an explicit entry, not loopback). Unset, only this machine edits.
EDITOR_GROUPS = _cfg("editor_groups", "NETINV_EDITOR_GROUPS", "")
# Where a view-only visitor can sign in again, '{rd}' for the page to return
# to (net.aspl.net: oauth2-proxy's sign_out, which comes back through sign-in).
SIGNIN_URL = _cfg("signin_url", "NETINV_SIGNIN_URL", "")


def subnet_prefix(subnet=None):
    """'192.168.1.0/24' -> '192.168.1.' (the /24 host prefix used for LAN checks)."""
    net = (subnet or SUBNET).split("/")[0]
    parts = net.split(".")
    return ".".join(parts[:3]) + "." if len(parts) == 4 else "192.168.1."

# AppNames: what each smart-home app calls this MAC ('tuya=Loft; smartthings=Fan
# Light'), refreshed by cloud runs; it can differ from the friendly Device name.
FIELDS = ["Device", "MAC", "IP", "Vendor", "Hostname", "Link", "Status",
          "FirstSeen", "LastSeen", "Source", "Notes", "RSSI", "AppNames", "Forgotten"]


def now_stamp():
    return dt.datetime.now().isoformat(timespec="seconds")


# Log lines from the long-running commands (watch, serve, agent): a timestamp,
# because on the Mac they go to a plain file (scan-jobs.sh), a level to grep
# for, and a flush, because under launchd, systemd or docker stdout is a pipe
# and a buffered warning would arrive hours late or die with the process.
# One-off commands keep plain print(): that output is for the person typing.
def log(msg, level="INFO"):
    logs.line(msg, level)
    trim_log()


# launchd never rotates the Mac's log files, so the process trims its own:
# past LOG_MAX bytes only the newest LOG_KEEP stay (over a week of the watch).
LOG_MAX, LOG_KEEP = 10_000_000, 5_000_000
_TRIM_LOCK = threading.Lock()


def trim_log(fd=None):
    """Cut the log this process writes to (stdout) once it is too big. Only a
    file opened the way launchd does, read-write and appending: a terminal, a
    pipe (journald, docker) or someone's own `> file` is left alone. Lines
    written during the cut itself can be lost. Returns True if it was cut."""
    try:
        import fcntl
        import stat
        fd = sys.stdout.fileno() if fd is None else fd
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= LOG_MAX:
            return False
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        if not flags & os.O_APPEND or flags & os.O_ACCMODE != os.O_RDWR:
            return False
        with _TRIM_LOCK:
            size = os.fstat(fd).st_size
            if size <= LOG_MAX:          # another thread just did it
                return False
            tail = os.pread(fd, LOG_KEEP, size - LOG_KEEP)
            tail = tail[tail.find(b"\n") + 1:]
            os.ftruncate(fd, 0)
            with open(os.dup(fd), "ab", closefd=True) as f:
                f.write(tail)
        return True
    except (ImportError, OSError, ValueError, AttributeError):
        return False                     # no such file descriptor: nothing to trim


def warn(msg):
    log(msg, "WARN")


def error(msg):
    log(msg, "ERROR")

MAC_RE = re.compile(r"\b([0-9a-fA-F]{1,2}(?::[0-9a-fA-F]{1,2}){5})\b")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def norm_mac(mac):
    """Normalize to upper-case, zero-padded, colon form. macOS `arp` drops
    leading zeros in octets (e.g. 4c:e5:c -> 4C:E5:0C), so pad each octet."""
    if not mac:
        return ""
    parts = mac.strip().replace("-", ":").split(":")
    if len(parts) != 6:
        return mac.strip().upper()
    try:
        return ":".join(f"{int(p, 16):02X}" for p in parts)
    except ValueError:
        return mac.strip().upper()


def ip_key(ip):
    try:
        return tuple(int(o) for o in ip.split("."))
    except (ValueError, AttributeError):
        return (999, 999, 999, 999)


def is_lan_ip(ip):
    return bool(ip) and ip.startswith(subnet_prefix()) and not ip.endswith(".255")


def better(new, old, bad=("", "N/A", "n/a", "?", "unknown")):
    """Prefer a meaningful new value, else keep the old one."""
    if new and new not in bad:
        return new
    return old or ""


# --------------------------------------------------------------------------- #
# master CSV load / save
# --------------------------------------------------------------------------- #
def load_master():
    rows = OrderedDict()  # MAC -> dict
    if not os.path.exists(MASTER):
        return rows
    for r in store.read_table(MASTER, need=("MAC", "Device")):
        mac = norm_mac(r.get("MAC", ""))
        if not mac:
            continue
        rows[mac] = {k: (r.get(k) or "").strip() for k in FIELDS}
        rows[mac]["MAC"] = mac
        # backfill FirstSeen for rows that predate first-seen tracking
        if not rows[mac]["FirstSeen"]:
            rows[mac]["FirstSeen"] = rows[mac]["LastSeen"]
    return rows


# What a person sets on a device. A long run (update, watch) keeps these if
# someone changed them on disk while it ran (the room board, `netinv name`).
# Forgotten: the date someone forgot a defunct device (the dashboard's Forget).
# The row stays, so a sync can't bring it back, but nothing shows it; the scan
# seeing the device again clears it.
USER_FIELDS = ("Device", "Notes", "Forgotten")


def shown(master):
    """master without the devices someone forgot."""
    return OrderedDict((m, r) for m, r in master.items() if not r.get("Forgotten"))


def forget_device(mac, today=None):
    """Forget a defunct device (POST /api/forget). (HTTP code, JSON body).
    Only a defunct one: something seen in the last STALE_DAYS is still live
    enough that hiding it would hide a problem."""
    master = load_master()
    row = master.get(norm_mac(mac or ""))
    if row is None:
        return 404, {"error": "unknown MAC"}
    if row["Status"] != "defunct":
        return 409, {"error": f"only defunct devices can be forgotten; this one is {row['Status']}"}
    row["Forgotten"] = today or dt.date.today().isoformat()
    save_master(master)
    write_reports(master)
    return 200, {"ok": True, "mac": row["MAC"], "forgotten": row["Forgotten"]}


def user_snapshot(rows):
    """{MAC: (Device, Notes, Forgotten)} as loaded, to detect edits made during a run."""
    return {m: tuple(r[f] for f in USER_FIELDS) for m, r in rows.items()}


def save_master(rows, base=None):
    """Write devices.csv atomically. With base (a user_snapshot taken when
    this run loaded the file), first take every Device/Notes value that
    changed on disk since then, and every MAC added there, so a slow scan
    cannot undo a rename made meanwhile."""
    with store.LOCK:                     # a sync in this process may be writing it too
        if base is not None:
            for mac, d in load_master().items():
                if mac not in rows:
                    if mac not in base:              # added while we ran (e.g. `name`)
                        rows[mac] = d
                    continue
                was = base.get(mac, ("",) * len(USER_FIELDS))
                for i, f in enumerate(USER_FIELDS):
                    if d[f] != was[i]:               # someone else changed it: theirs wins
                        rows[mac][f] = d[f]
        # sorted by IP address (devices with no current IP sort last)
        ordered = sorted(rows.values(), key=lambda r: ip_key(r["IP"]))
        store.write_rows(MASTER, FIELDS, ordered)    # atomic: readers never see half a file


# --------------------------------------------------------------------------- #
# data sources -> list of sightings  {mac, ip, vendor, hostname, source, online}
# --------------------------------------------------------------------------- #
def import_csv(path):
    out = []
    if not os.path.exists(path):
        print(f"  ! import csv not found: {path}")
        return out
    with open(path, newline="") as f:
        for r in csv.DictReader(f, delimiter=";"):
            mac = norm_mac(r.get("Mac") or r.get("MAC") or "")
            if not mac:
                continue
            out.append({
                "mac": mac,
                "ip": (r.get("IP") or "").strip(),
                "vendor": (r.get("Vendor") or "").strip(),
                "hostname": (r.get("Host") or "").strip(),
                "source": "csv",
                "online": False,  # an old export is not "seen now"
            })
    print(f"  imported {len(out)} rows from {path}")
    return out


def local_scan(do_sweep=True):
    """nmap ping-sweep (populates ARP) then read the system ARP table."""
    if do_sweep:
        logs.note(f"ping-sweeping {SUBNET} (nmap -sn)...")
        try:
            # -T4: on a LAN it finds the same hosts in less time, and slow_sweep
            # asks the ones it missed again
            subprocess.run(["nmap", "-sn", "-n", "-T4", SUBNET],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=180)
        except FileNotFoundError:
            logs.problem("nmap not found - relying on existing ARP cache")
        except subprocess.TimeoutExpired:
            logs.problem("nmap sweep timed out - using whatever ARP learned so far")
        slow_sweep(set(arp_table()))

    hosts = arp_table()
    names = reverse_names(hosts)
    out = [{"mac": mac, "ip": ip, "vendor": "", "hostname": names.get(ip, ""),
            "source": "scan", "online": True}
           for ip, mac in hosts.items()]
    logs.note(f"local scan found {len(out)} hosts on {SUBNET}")
    return out


def slow_sweep(known, wait=3, batch=64):
    """Ping every subnet address nmap's sweep did not put in ARP, with a
    longer wait. Wi-Fi devices in power-save answer in 1-2 s, after an
    unprivileged nmap has given up, so they never reached the ARP table."""
    import ipaddress
    try:
        net = ipaddress.ip_network(SUBNET, strict=False)
    except ValueError:
        return
    if net.num_addresses > 1024:                 # a /22 at most; no flooding big nets
        return
    # The timeout flag differs: macOS -t <s> (Linux -t is the TTL), Linux -W <s>.
    flag = "-t" if sys.platform == "darwin" else "-W"
    todo = [str(ip) for ip in net.hosts() if str(ip) not in known]
    for n in range(0, len(todo), batch):
        procs = []
        for ip in todo[n:n + batch]:
            try:
                procs.append(subprocess.Popen(["ping", "-c", "1", flag, str(wait), ip],
                                              stdout=subprocess.DEVNULL,
                                              stderr=subprocess.DEVNULL))
            except OSError:
                break
        for p in procs:
            try:
                p.wait(wait + 2)
            except subprocess.TimeoutExpired:
                p.kill()


def live_hosts(via=None, key=None):
    """{MAC: IP} for hosts that answer a sweep *now*. Unlike arp_table()
    alone, this drops hosts that left: macOS keeps ARP entries ~20 minutes,
    so a camera that just went back to sleep would still look present.

    Without root, nmap -sn only sees hosts answering TCP 80/443, which most
    IoT devices ignore. via='user@host' runs a root ARP sweep (sudo -n nmap)
    on another machine on the LAN instead, e.g. a Raspberry Pi."""
    cmd = ["nmap", "-sn", "-n", "-T4", SUBNET]
    if via:
        cmd = (["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
               + (["-i", os.path.expanduser(key)] if key else [])
               + [via, "sudo -n nmap -sn -n -PR -T5 --max-retries 1 " + SUBNET])  # ~4 s
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=120).stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return {}
    hosts, ip = {}, None
    for line in out.splitlines():
        m = re.match(r"Nmap scan report for (\d+\.\d+\.\d+\.\d+)", line)
        if m:
            ip = m.group(1)
            hosts.setdefault(ip, "")
        m = re.match(r"MAC Address: ([0-9A-Fa-f:]{17})", line)
        if m and ip:
            hosts[ip] = norm_mac(m.group(1))          # root nmap reports the MAC itself
    arp = arp_table()
    return {mac or arp.get(ip, ""): ip for ip, mac in hosts.items() if mac or arp.get(ip)}


def arp_table():
    """Return {ip: MAC} for LAN hosts in the system ARP cache."""
    table = {}
    # `arp` lives in /usr/sbin on Debian/Raspberry Pi OS, which is NOT on a
    # non-login shell's PATH — so a bare "arp" raises FileNotFoundError, the
    # except below swallows it, and the scan reports "0 hosts" as though the
    # network were empty. Look the binary up explicitly instead of trusting PATH.
    arp_bin = shutil.which("arp") or next(
        (p for p in ("/usr/sbin/arp", "/sbin/arp", "/usr/bin/arp") if os.path.exists(p)), None
    )
    if not arp_bin:
        logs.problem("arp not found (looked on PATH, /usr/sbin, /sbin, /usr/bin)")
        return table
    try:
        arp = subprocess.run([arp_bin, "-an"], capture_output=True, text=True, timeout=15).stdout
    except Exception as e:  # noqa: BLE001
        logs.problem(f"arp failed: {e}")
        return table
    for line in arp.splitlines():
        # Two output formats, and they differ in a way that matters:
        #   BSD/macOS    ? (10.0.0.42) at aa:bb:cc:00:11:22 on en0 ifscope [ethernet]
        #   GNU net-tools ? (10.0.0.42) at aa:bb:cc:00:11:22 [ether] on wlan0
        # The Linux form puts "[ether]" between the MAC and "on", so the older
        # pattern `at (...) on` matched nothing at all on Linux — every scan
        # silently returned an empty table. Anchor on the MAC's shape instead of
        # on the word that follows it. The {11,17} bound keeps "<incomplete>"
        # out without needing a separate check.
        m_ip = re.search(r"\((\d+\.\d+\.\d+\.\d+)\)", line)
        m_mac = re.search(r"at ([0-9a-fA-F:]{11,17})\b", line)
        if not (m_ip and m_mac):
            continue
        ip = m_ip.group(1)
        if not is_lan_ip(ip):
            continue
        mac = norm_mac(m_mac.group(1))
        if mac == "FF:FF:FF:FF:FF:FF" or mac.startswith(("01:00:5E", "33:33")):
            continue
        table[ip] = mac
    return table


def reverse_name(ip):
    """The name server's name for ip, without its domain, or ''. Can block for
    as long as the system's resolver likes: use reverse_names."""
    try:
        return socket.gethostbyaddr(ip)[0].split(".")[0]
    except (OSError, UnicodeError):
        return ""


def reverse_names(ips, wait=5.0, workers=16):
    """{ip: name} for those with one, asked side by side and given up on after
    `wait` seconds in all. The name server may be the internet provider's: with
    the connection down each question takes many seconds to fail, which one
    after another held a scan up for minutes. Python can't time out a lookup
    (socket.setdefaulttimeout doesn't apply), so a stuck one is left behind in
    a daemon thread, which takes no more work after the deadline."""
    import queue
    todo, done = queue.SimpleQueue(), queue.SimpleQueue()
    ips = list(dict.fromkeys(ips))
    for ip in ips:
        todo.put(ip)
    end = time.monotonic() + wait

    def work():
        while time.monotonic() < end:
            try:
                ip = todo.get_nowait()
            except queue.Empty:
                return
            done.put((ip, reverse_name(ip)))

    for _ in range(min(workers, len(ips))):
        threading.Thread(target=work, daemon=True, name="name lookup").start()
    out = {}
    for n in range(len(ips)):
        try:
            ip, name = done.get(timeout=max(0, end - time.monotonic()))
        except queue.Empty:
            logs.problem(f"name lookups: no answer for {len(ips) - n} of {len(ips)} addresses "
                         f"in {wait:g} s (name server slow, or the internet down?)")
            break
        if name:
            out[ip] = name
    return out


def ssdp_discover(timeout=3):
    """SSDP/UPnP discovery: M-SEARCH, then fetch each device-description XML and
    read its <friendlyName>/<modelName>/<manufacturer>. friendlyName is usually
    the *user-assigned* name (e.g. 'Family Room TV'), so it makes an excellent
    discovered name. IP is mapped to a MAC via the ARP table."""
    msg = ("M-SEARCH * HTTP/1.1\r\n"
           "HOST:239.255.255.250:1900\r\n"
           'MAN:"ssdp:discover"\r\n'
           "MX:2\r\nST:ssdp:all\r\n\r\n").encode()
    locs = {}
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.settimeout(timeout)
        s.sendto(msg, ("239.255.255.250", 1900))
        while True:
            try:
                data, addr = s.recvfrom(4096)
            except socket.timeout:
                break
            m = re.search(rb"LOCATION:\s*(\S+)", data, re.I)
            if m and is_lan_ip(addr[0]):
                locs.setdefault(addr[0], m.group(1).decode("ascii", "replace"))
    except OSError as e:
        logs.problem(f"SSDP failed: {e}")
        return []
    finally:
        try:
            s.close()
        except Exception:  # noqa: BLE001
            pass

    import sync
    ip2mac = arp_table()
    out = []
    for ip, url in locs.items():
        name = vendor = ""
        # The reply is from anything on the Wi-Fi: fetch its description only
        # over http from a LAN address, never following a redirect, so it
        # can't point this Mac at a file:// path or a host on the internet.
        u = urllib.parse.urlsplit(url)
        if u.scheme != "http" or not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", u.hostname or "") \
                or not is_lan_ip(u.hostname):
            continue
        try:
            with sync.agent_opener().open(url, timeout=4) as r:
                # a description is a few KB; any device on the LAN can answer
                xml = r.read(65536).decode("utf-8", "replace")
            fn = re.search(r"<friendlyName>([^<]+)</friendlyName>", xml, re.I)
            mn = re.search(r"<modelName>([^<]+)</modelName>", xml, re.I)
            mf = re.search(r"<manufacturer>([^<]+)</manufacturer>", xml, re.I)
            name = (fn.group(1).strip() if fn else "") or (mn.group(1).strip() if mn else "")
            vendor = mf.group(1).strip() if mf else ""
        except Exception:  # noqa: BLE001
            continue
        mac = ip2mac.get(ip)
        if mac and name:
            out.append({"mac": mac, "ip": ip, "vendor": vendor, "hostname": name,
                        "source": "ssdp", "online": True})
    logs.note(f"SSDP discovered {len(out)} named devices")
    return out


# Common DNS-SD service types worth probing directly. The meta-query
# (_services._dns-sd._udp.local) enumerates whatever else is advertised, but
# asking for the popular ones by name makes discovery faster and more reliable.
_MDNS_SERVICES = [
    "_services._dns-sd._udp.local",   # meta-query: list all advertised services
    "_airplay._tcp.local",            # Apple TV / AirPlay
    "_raop._tcp.local",               # AirPlay audio (HomePod, receivers)
    "_googlecast._tcp.local",         # Chromecast / Google / Nest
    "_spotify-connect._tcp.local",
    "_ipp._tcp.local", "_ipps._tcp.local", "_printer._tcp.local",  # printers
    "_hap._tcp.local", "_homekit._tcp.local",   # HomeKit accessories
    "_companion-link._tcp.local",     # Apple devices
    "_amzn-wplay._tcp.local",         # Amazon devices
    "_matter._tcp.local", "_matterc._udp.local",
    "_http._tcp.local", "_workstation._tcp.local",
]


def _dns_encode_name(name):
    out = b""
    for label in name.split("."):
        if label:
            b = label.encode("utf-8")
            out += bytes([len(b)]) + b
    return out + b"\x00"


def _dns_read_name(buf, off):
    """Parse a (possibly compression-pointer'd) DNS name.
    Return (labels, offset-past-name-in-the-record-stream)."""
    labels, jumped, next_off, steps = [], False, off, 0
    while off < len(buf):
        length = buf[off]
        if length == 0:
            off += 1
            if not jumped:
                next_off = off
            break
        if length & 0xC0 == 0xC0:              # compression pointer
            if off + 1 >= len(buf):
                break
            ptr = ((length & 0x3F) << 8) | buf[off + 1]
            if not jumped:
                next_off = off + 2
            off, jumped, steps = ptr, True, steps + 1
            if steps > 64:                     # guard against pointer loops
                break
            continue
        off += 1
        labels.append(buf[off:off + length].decode("utf-8", "replace"))
        off += length
    return labels, next_off


def _parse_mdns(buf, a_recs, srv, txt, instances, ports=None):
    """Accumulate A / PTR / SRV / TXT records from one mDNS response packet.
    `ports`, if given, collects each SRV record's port."""
    if len(buf) < 12:
        return
    qd, an, ns, ar = struct.unpack(">HHHH", buf[4:12])
    off = 12
    for _ in range(qd):                        # skip questions
        _, off = _dns_read_name(buf, off)
        off += 4
    for _ in range(an + ns + ar):
        name_labels, off = _dns_read_name(buf, off)
        if off + 10 > len(buf):
            return
        rtype, _rclass, _ttl, rdlen = struct.unpack(">HHIH", buf[off:off + 10])
        off += 10
        rend = off + rdlen
        low = ".".join(name_labels).lower()
        if rtype == 1 and rdlen == 4:                       # A record
            ip = ".".join(str(b) for b in buf[off:off + 4])
            if is_lan_ip(ip):
                a_recs[low] = ip
        elif rtype == 12:                                   # PTR -> instance
            inst_labels, _ = _dns_read_name(buf, off)
            if inst_labels and not inst_labels[0].startswith("_"):
                instances.setdefault(".".join(inst_labels).lower(), inst_labels[0])
        elif rtype == 33 and rdlen >= 7:                    # SRV -> target host
            tgt_labels, _ = _dns_read_name(buf, off + 6)
            srv[low] = ".".join(tgt_labels).lower()
            if ports is not None and off + 6 <= len(buf):   # truncated packet: no port
                ports[low] = struct.unpack(">H", buf[off + 4:off + 6])[0]
            if name_labels:
                instances.setdefault(low, name_labels[0])
        elif rtype == 16:                                   # TXT key=value pairs
            d, p = {}, off
            while p < rend:
                l = buf[p]
                p += 1
                if l == 0 or p + l > rend:
                    break
                kv = buf[p:p + l].decode("utf-8", "replace")
                p += l
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    d[k.lower()] = v
            if d:
                txt.setdefault(low, {}).update(d)
        off = rend


def mdns_discover(timeout=3):
    """mDNS / DNS-SD discovery (source 'mdns'). Multicast a PTR query for a set
    of common service types plus the DNS-SD meta-query, then parse the A/PTR/
    SRV/TXT replies. DNS-SD *instance* names are user-assigned (e.g. 'Living
    Room Apple TV') and TXT 'fn='/'md=' give friendly-name/model — all excellent
    discovered data, and unlike OUI they survive MAC randomization. IP -> MAC
    via the ARP table."""
    a_recs, srv, txt, instances, ports = {}, {}, {}, {}, {}
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        s.settimeout(timeout)
        header = struct.pack(">HHHHHH", 0, 0, 1, 0, 0, 0)
        for svc in _MDNS_SERVICES:
            pkt = header + _dns_encode_name(svc) + struct.pack(">HH", 12, 1)  # PTR/IN
            try:
                s.sendto(pkt, ("224.0.0.251", 5353))
            except OSError:
                pass
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                data, addr = s.recvfrom(9000)
            except socket.timeout:
                break
            if is_lan_ip(addr[0]):
                try:
                    _parse_mdns(data, a_recs, srv, txt, instances, ports)
                except (struct.error, IndexError, ValueError):
                    pass                     # one malformed packet must not end the scan
    except OSError as e:
        logs.problem(f"mDNS failed: {e}")
        return []
    finally:
        try:
            s.close()
        except Exception:  # noqa: BLE001
            pass

    ip2mac = arp_table()
    spotify = _spotify_names({
        inst: (a_recs.get(srv.get(inst)), ports.get(inst), txt.get(inst, {}).get("cpath", "/"))
        for inst in instances if inst.endswith("._spotify-connect._tcp.local")})
    out, seen_ip = [], set()
    # 1) service instances -> friendly name + model, resolved to an IP via SRV/A
    for inst_low, label in instances.items():
        host = srv.get(inst_low)
        ip = a_recs.get(host) if host else None
        if not ip:
            continue
        t = dict(txt.get(inst_low, {}))
        if inst_low in spotify:                  # getInfo name beats 'SpotifyConnect #4'
            t["fn"], t["md"] = spotify[inst_low]
        name = t.get("fn") or t.get("n") or label            # fn= beats a UUID label
        # AirPlay/RAOP instances are 'DEADBEEF1234@Living Room' -> keep the label.
        name = re.sub(r"^[0-9A-Fa-f]{6,}@", "", name).strip()
        # md=/am= is a model string; skip _raop's numeric 'md=0,1,2' metadata list.
        model = _clean_model(t.get("md") or t.get("model") or t.get("am") or "")
        mac = ip2mac.get(ip)
        if mac and name and not _looks_like_id(name):
            # model is carried separately: it fills an *empty* Vendor but must
            # never clobber the authoritative OUI manufacturer (see merge()).
            out.append({"mac": mac, "ip": ip, "vendor": "", "model": model,
                        "hostname": name, "source": "mdns", "online": True})
            seen_ip.add(ip)
    # 2) plain A-record hostnames for IPs no service instance covered
    for host, ip in a_recs.items():
        if ip in seen_ip:
            continue
        name = host.split(".")[0]
        mac = ip2mac.get(ip)
        if mac and name and not _looks_like_id(name):
            out.append({"mac": mac, "ip": ip, "vendor": "", "hostname": name,
                        "source": "mdns", "online": True})
            seen_ip.add(ip)
    logs.note(f"mDNS discovered {len(out)} named devices")
    return out


def _spotify_names(targets, timeout=2):
    """{instance: (name, model)} from each Spotify Connect speaker's zeroconf
    getInfo. targets is {instance: (ip, port, cpath)}. Speakers that report
    their own name (receivers, TVs) give it; Echos leave remoteName blank, so
    the brand + model ('Amazon Echo Dot with clock') stands in."""
    import json as _json
    from concurrent.futures import ThreadPoolExecutor

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):   # a speaker never redirects; refuse
            return None                         # so a reply can't point us off-LAN
    opener = urllib.request.build_opener(_NoRedirect)

    def one(item):
        inst, (ip, port, cpath) = item
        if not ip or not is_lan_ip(ip) or not 0 < (port or 0) < 65536 \
                or not re.fullmatch(r"/?[A-Za-z0-9_\-/]*", cpath or "") or ".." in cpath:
            return inst, None
        url = f"http://{ip}:{port}/{cpath.lstrip('/')}?action=getInfo"
        try:
            with opener.open(url, timeout=timeout) as r:
                info = _json.loads(r.read(65536))
        except Exception:  # noqa: BLE001 — a silent speaker just keeps its label
            return inst, None
        if not isinstance(info, dict):
            return inst, None
        model = " ".join(str(info.get("modelDisplayName") or "").replace("_", " ").split())
        brand = " ".join(str(info.get("brandDisplayName") or "").split())
        brand = brand[:1].upper() + brand[1:]
        name = " ".join(str(info.get("remoteName") or "").split())
        if not name and model:
            name = model if model.lower().startswith(brand.lower()) else f"{brand} {model}".strip()
        return inst, ((name, model) if name else None)

    if not targets:
        return {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        return {k: v for k, v in pool.map(one, targets.items()) if v}


def _clean_model(s):
    """A TXT model value is only useful if it names something. Reject pure
    digit/comma lists (e.g. _raop 'md=0,1,2' metadata formats, not a model)."""
    s = (s or "").strip()
    return s if re.search(r"[A-Za-z]", s) else ""


def _looks_like_id(name):
    """True for opaque machine IDs (long hex blobs / UUIDs) that make poor names."""
    n = (name or "").strip()
    return bool(re.fullmatch(r"[0-9A-Fa-f]{8,}(-[0-9A-Fa-f]{4,})*", n)) \
        or bool(re.fullmatch(r"[0-9A-Fa-f-]{25,}", n))


def _router_valid(html):
    """A real connected-devices page carries the device JS arrays."""
    return "onlineHostMAC" in html or "offlineHostMAC" in html


def _router_cooldown_remaining():
    """Minutes left on the self-imposed lockout cooldown (0 = clear)."""
    if not os.path.exists(ROUTER_COOLDOWN_FILE):
        return 0
    try:
        t = dt.datetime.fromisoformat(open(ROUTER_COOLDOWN_FILE).read().strip())
    except (ValueError, OSError):
        return 0
    left = ROUTER_COOLDOWN_MIN - (dt.datetime.now() - t).total_seconds() / 60
    return max(0, int(left + 0.999))


def source_ok(source, ok, count=None, message=""):
    """Record one read of a data source in source_health.json (never raises)."""
    import health
    try:
        health.record(SOURCE_HEALTH, source, ok, count=count, message=message)
    except OSError as e:
        warn(f"couldn't record {source} health in {SOURCE_HEALTH}: {e}")


_ROUTER_WHY = [""]


def router_scan(user, password):
    """Read the gateway's device list (_router_read), and record in
    source_health.json whether it worked and, if not, why."""
    _ROUTER_WHY[0] = ""
    rows = _router_read(user, password)
    source_ok("gateway", bool(rows), count=len(rows) or None,
              message="" if rows else (_ROUTER_WHY[0] or "no device data"))
    return rows


def _router_read(user, password):
    """Scrape the Xfinity/Technicolor gateway's connected-devices page.

    Session reuse: the authenticated cookie is cached to router_cookies.txt and
    tried first on every run, so we log in only when the session has expired.
    Repeated logins trip the gateway's brute-force lockout — this avoids that.
    On a detected lockout we back off for ROUTER_COOLDOWN_MIN minutes.
    """
    cd = _router_cooldown_remaining()
    if cd > 0:
        logs.problem(f"router in lockout cooldown (~{cd} min left); skipping login")
        _ROUTER_WHY[0] = f"login failed recently; waiting {cd} min before retrying"
        return []

    base = f"http://{ROUTER_HOST}"
    cj = http.cookiejar.MozillaCookieJar(ROUTER_COOKIES)
    if os.path.exists(ROUTER_COOKIES):
        try:
            cj.load(ignore_discard=True, ignore_expires=True)
        except Exception:  # noqa: BLE001
            pass
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    opener.addheaders = [("User-Agent", "Mozilla/5.0 netinv")]

    # 1) Try the cached session first — no login.
    html = ""
    try:
        html = opener.open(f"{base}/connected_devices_computers.jst",
                           timeout=15).read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        html = ""

    if _router_valid(html):
        print("  router: reusing cached session (no login)")
    else:
        # 2) Session missing/expired -> log in once.
        if not password:
            logs.problem("router: no password available; skipping")
            _ROUTER_WHY[0] = "no gateway password stored (netinv set-router-password)"
            return []
        try:
            opener.open(f"{base}/index.jst", timeout=10).read()
            data = urllib.parse.urlencode(
                {"username": user, "password": password, "locale": "false"}).encode()
            opener.open(f"{base}/check.jst", data=data, timeout=10).read()
            html = opener.open(f"{base}/connected_devices_computers.jst",
                               timeout=15).read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            logs.problem(f"router login/scrape failed: {e}")
            _ROUTER_WHY[0] = f"couldn't reach the gateway: {e}"
            return []
        if not _router_valid(html):
            # The page can't tell us why: every gateway page carries "locked"
            # (a translated lockout warning, the "Blocked" menu), so a wrong
            # password looked like a lockout. Back off either way, since
            # retrying a bad password each run is what trips the real lockout.
            with open(ROUTER_COOLDOWN_FILE, "w") as f:
                f.write(now_stamp())
            logs.problem(f"router login failed (no device data): wrong password, or the "
                  f"gateway locked the account.\n    Not retrying for {ROUTER_COOLDOWN_MIN} "
                  f"min. Check the password at http://{ROUTER_HOST}, then run "
                  f"./netinv.py set-router-password (clears the wait).")
            _ROUTER_WHY[0] = ("login refused: wrong password, or the gateway locked the "
                              "account (check it at the gateway, then netinv set-router-password)")
            return []
        try:
            cj.save(ignore_discard=True, ignore_expires=True)
            os.chmod(ROUTER_COOKIES, 0o600)
            print("  router: logged in (session cached for reuse)")
        except OSError as e:
            # Without the cache every poll logs in afresh, which is what trips
            # the gateway's lockout: say so, don't claim it was cached.
            warn(f"router: logged in, but couldn't cache the session in "
                 f"{ROUTER_COOKIES} ({e}); each poll will log in again")

    # success -> clear any stale cooldown marker
    if os.path.exists(ROUTER_COOLDOWN_FILE):
        try:
            os.remove(ROUTER_COOLDOWN_FILE)
        except OSError:
            pass

    with open(os.path.join(DATA_DIR, "router_devices_raw.html"), "w") as f:
        f.write(html)
    sightings = parse_router_html(html)
    print(f"  router reported {len(sightings)} devices "
          f"({sum(s['online'] for s in sightings)} online)")
    return sightings


def _js_array(html, var):
    """Extract a JavaScript string array `var <var> = ["a","b",...];`."""
    m = re.search(r"var\s+" + re.escape(var) + r"\s*=\s*\[(.*?)\]", html, re.S)
    if not m:
        return []
    return re.findall(r'"([^"]*)"', m.group(1))


def parse_router_html(html):
    """Parse the Xfinity/Technicolor connected-devices page.

    Hostname + MAC + online/offline come from parallel JS arrays
    (onlineHostNameArr/onlineHostMAC and the offline equivalents). The current
    IP per device is rendered in the HTML as
        IPv4 Address</b><br/></dd><IP><dd>...MAC Address</b><br/></dd><MAC>
    """
    # MAC -> IP from the rendered HTML blocks
    ip_by_mac = {}
    for ip, mac, _ in re.findall(
            r"IPv4 Address</b><br/?></dd>\s*([\d.]+)\s*<dd>\s*<b[^>]*>MAC Address"
            r"</b><br/?></dd>\s*(([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2})", html):
        ip_by_mac[norm_mac(mac)] = ip

    # MAC -> connection medium (Ethernet / Wi-Fi 2.4|5|6 GHz) from the per-device
    # connection-type cell that follows each MAC.
    link_by_mac = {}
    for mac, _, ct in re.findall(
            r"MAC Address</b><br/?></dd>\s*(([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2})"
            r".*?headers='connection-type'[^>]*>\s*<span[^>]*>\s*([^<]+?)\s*</span>",
            html, re.S):
        link_by_mac[norm_mac(mac)] = re.sub(r"\s+", " ", ct).strip()

    # MAC -> Wi-Fi signal strength ('-NN dBm') from the per-device rssi-level
    # cell. The lookahead keeps the match inside one device block (Ethernet
    # clients show a non-numeric cell and are skipped, leaving rssi absent).
    rssi_by_mac = {}
    for m in re.finditer(
            r"MAC Address</b><br/?></dd>\s*(([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2})"
            r"(?:(?!MAC Address</b>).)*?headers='rssi-level'[^>]*>\s*(-?\d+)\s*dBm",
            html, re.S):
        rssi_by_mac[norm_mac(m.group(1))] = int(m.group(3))

    out = []
    for prefix, online in (("online", True), ("offline", False)):
        macs = _js_array(html, f"{prefix}HostMAC")
        names = _js_array(html, f"{prefix}HostNameArr")
        for i, raw_mac in enumerate(macs):
            mac = norm_mac(raw_mac)
            if mac.count(":") != 5:
                continue
            name = names[i].strip() if i < len(names) else ""
            out.append({
                "mac": mac,
                "ip": ip_by_mac.get(mac, ""),
                "vendor": "",
                "hostname": name,
                "link": link_by_mac.get(mac, ""),
                "rssi": rssi_by_mac.get(mac),
                "source": "router",
                "online": online,
            })

    # de-dup by MAC; prefer an online entry, then one carrying an IP
    dedup = {}
    for s in out:
        cur = dedup.get(s["mac"])
        if cur is None or (s["online"] and not cur["online"]) \
                or (s["ip"] and not cur["ip"]):
            dedup[s["mac"]] = s
    return list(dedup.values())


# --------------------------------------------------------------------------- #
# merge
# --------------------------------------------------------------------------- #
def name_quality(name):
    """Score how 'friendly' a discovered name is (higher = better as a label).
      3 = human name ('Family Room TV', 'Roku Premiere')
      2 = model/hostname token ('iPhone-68', 'ESP_921C68', 'HS200')
      1 = junk (raw MAC, 'wlan0-53', 'lwip', bare 12-hex)
      0 = empty
    """
    n = (name or "").strip()
    if not n:
        return 0
    low = n.lower()
    if re.fullmatch(r"([0-9a-f]{2}:){5}[0-9a-f]{2}", low) \
            or re.fullmatch(r"[0-9a-f]{12}", low) \
            or low.startswith(("wlan0", "lwip", "espressif")) \
            or re.fullmatch(r"(stream)?spotifyconnect( ?[#(]\d+\)?)?", low):
        return 1
    if " " in n or "-" in n and re.search(r"[A-Za-z]{3,}\s|\s[A-Za-z]{3,}", n):
        return 3
    if re.search(r"[A-Za-z]{2,}.*[A-Za-z]{2,}", n) and not re.search(r"\d{4,}", n):
        return 3 if " " in n else 2
    return 2


def same_vendor(a, b):
    """True when two non-empty vendor names are one maker ('Samsung' in
    'Samsung Electronics')."""
    a, b = (a or "").strip().lower(), (b or "").strip().lower()
    return bool(a and b) and (a in b or b in a)


# A poll that finds well under this share of the devices online before it
# (and at least PARTIAL_MIN of them were) saw only part of the network: a
# sweep skipped, the gateway listing just its own clients. It records who
# it saw but marks nobody as gone, so histories and offline alerts aren't
# fed made-up departures. watch accepts the drop after PARTIAL_POLLS such
# polls in a row (a real mass departure, a power cut).
PARTIAL_SHARE = 0.6
PARTIAL_MIN = 10
PARTIAL_POLLS = 3


def is_partial(was_online, now_online):
    """True when a poll saw too few of the devices that were online."""
    return was_online >= PARTIAL_MIN and now_online < PARTIAL_SHARE * was_online


def merge(master, sightings, guard=True):
    """Fold one poll's sightings into master; returns the MACs online now.
    guard: when the poll looks partial (is_partial), devices it didn't see
    keep their status, and merge.partial is set for the caller to report."""
    was_online = sum(1 for r in master.values() if r.get("Status") == "online")
    # The gateway is authoritative for online/offline when it ran: the local
    # ARP cache keeps stale entries, so a device the router lists as offline is
    # offline even if it lingers in ARP.
    router_ran = any(s["source"] == "router" for s in sightings)
    router_online, router_offline, scan_seen = set(), set(), set()
    # Heard announcing itself (DHCP/ARP) since the last poll. Anything on the
    # LAN can send an ARP or DHCP packet naming any MAC and IP, so a heard
    # packet is a hint, never an authority: it can't create a device, move a
    # recorded IP, or overrule the router. It refreshes LastSeen (a sleeper
    # like a pool sensor stays on Wi-Fi ~2 minutes, between polls), and counts
    # as online only when the router didn't say offline.
    heard = set()
    arp_ip = {}

    for s in sightings:
        mac = s["mac"]
        row = master.get(mac)
        if s["source"] == "listen":
            if row is not None:
                heard.add(mac)
                if not row["IP"] and s["ip"]:
                    row["IP"] = s["ip"]
            continue
        if row is None and s.get("hint"):
            continue                    # a cache entry nobody answered for: no new device
        if row is None:
            row = {k: "" for k in FIELDS}
            row["MAC"] = mac
            row["FirstSeen"] = now_stamp()        # brand-new device
            master[mac] = row
        row["IP"] = better(s["ip"], row["IP"])
        # Sources spell a maker differently (OUI 'Samsung Electronics', SSDP
        # 'Samsung'); keep the stored one so it doesn't flip every poll.
        if not same_vendor(s["vendor"], row["Vendor"]):
            row["Vendor"] = better(s["vendor"], row["Vendor"])
        # A discovered model (e.g. mDNS 'md=Mac15,11') is fill-only: it names a
        # device whose MAC is randomized so OUI found nothing, but it must not
        # override a real manufacturer that OUI/router already supplied.
        if s.get("model") and not row["Vendor"]:
            row["Vendor"] = s["model"]
        row["Link"] = better(s.get("link", ""), row["Link"])
        # RSSI is a live per-scan reading from the gateway; refresh when present.
        if s.get("rssi") is not None:
            row["RSSI"] = str(s["rssi"])
        # keep the highest-quality discovered name (SSDP friendly > router > raw)
        if name_quality(s["hostname"]) > name_quality(row["Hostname"]):
            row["Hostname"] = s["hostname"].strip()
        # accumulate distinct sources
        srcs = set(filter(None, row["Source"].split("+"))) | {s["source"]}
        row["Source"] = "+".join(sorted(srcs))

        if s["source"] == "router":
            (router_online if s["online"] else router_offline).add(mac)
        elif s["online"]:
            scan_seen.add(mac)
        if s["source"] == "scan" and s["ip"]:
            arp_ip[mac] = s["ip"]       # what the ARP cache maps this MAC to now

    online_now = {}
    for mac, row in master.items():
        if mac in router_online:
            online = True
        elif mac in router_offline:
            online = False          # router says offline -> trust it over stale ARP and the listener
            if mac in heard:        # ...but it was heard here since the last poll
                row["LastSeen"] = dt.date.today().isoformat()
        elif mac in heard:
            online = True           # the router doesn't list it; hearing it is all there is
        elif mac in scan_seen and not (router_ran and mac in router_offline):
            online = True           # on the wire but unknown to the gateway
        else:
            online = False
        online_now[mac] = online
    merge.partial = guard and is_partial(was_online, sum(online_now.values()))
    seen_now = set()
    for mac, row in master.items():
        if online_now[mac]:
            row["Status"] = "online"
            row["LastSeen"] = dt.date.today().isoformat()   # asked each time: a watch runs for days
            row["Forgotten"] = ""        # forgotten, but it came back: show it again
            seen_now.add(mac)
        elif not (merge.partial and row["Status"] == "online"):
            row["Status"] = stale_status(row["LastSeen"], is_guest(row))
    release_stale_ips(master, seen_now, arp_ip)
    return seen_now


merge.partial = False

LAST_IP_NOTE = "last IP"
_LAST_IP_RE = re.compile(re.escape(LAST_IP_NOTE) + r" \S+ \((?:now|later) [^)]*\);? ?")


def _ip_claim(r, arp_ip=None):
    """Who has the better claim to an IP when no one is online on it: the
    device the ARP cache maps to it now, then the one seen last (DHCP gave it
    the address most recently; LastSeen is only a date), then the one that
    joined last; a forgotten row never wins."""
    return (not r.get("Forgotten"), (arp_ip or {}).get(r["MAC"]) == r["IP"],
            r.get("LastSeen") or "", r.get("FirstSeen") or "")


def release_stale_ips(master, seen_now, arp_ip=None):
    """One row per IP. The device online on an IP now holds it; when none is,
    the one with the best claim (_ip_claim: the ARP cache's, else the one
    seen last) does. Every other row showing that
    IP (DHCP gave it to someone else) loses it, so a monitor can't ping the
    new holder and call the old device up. The old address is kept in its
    Notes: 'last IP 192.168.1.127 (now Smart Ice Maker)' when the holder is
    online, '(later Patio Door Sensor)' when it is the newer of two offline
    devices. Two online on one IP (a mesh bridge) both keep it. Returns
    [(mac, ip, holder name)]."""
    holders, by_ip = {}, {}
    for mac in seen_now:
        ip = master[mac]["IP"]
        if ip:
            holders.setdefault(ip, master[mac])
    for r in master.values():
        if r["IP"] and r["MAC"] not in seen_now:
            by_ip.setdefault(r["IP"], []).append(r)
    released = []
    for ip, rows in by_ip.items():
        holder, word = holders.get(ip), "now"
        if holder is None:
            if len(rows) < 2:
                continue
            holder, word = max(rows, key=lambda r: _ip_claim(r, arp_ip)), "later"
        for r in rows:
            if r is holder:
                continue
            name = holder["Device"] or holder["Hostname"] or holder["MAC"]
            note = f"{LAST_IP_NOTE} {ip} ({word} {name.replace(')', '')})"
            rest = _LAST_IP_RE.sub("", r.get("Notes") or "").strip()
            r["Notes"] = f"{note}; {rest}" if rest else note
            released.append((r["MAC"], ip, name))
            r["IP"] = ""
    for r in master.values():           # got its address back: the note is history
        if r["IP"] and f"{LAST_IP_NOTE} {r['IP']} (" in (r.get("Notes") or ""):
            r["Notes"] = re.sub(re.escape(f"{LAST_IP_NOTE} {r['IP']} (") + r"[^)]*\);? ?", "",
                                r["Notes"]).strip()
    return released


def poll_is_blind(sightings):
    """True when this machine's own scan heard nobody. The listener's packets
    don't count: they come from another host, and merge() would read them as
    "everything else went offline"."""
    return not any(s["source"] != "listen" for s in sightings)


def stale_status(last_seen, guest=False):
    # No LastSeen means the device has never been confirmed live (only imported
    # from the old export) -> treat as retired/defunct.
    if not last_seen:
        return "defunct"
    try:
        d = dt.date.fromisoformat(last_seen[:10])
    except ValueError:
        return "defunct"
    age = (dt.date.today() - d).days
    return "offline" if age <= (GUEST_STALE_DAYS if guest else STALE_DAYS) else "defunct"


def is_guest(row):
    """Probably a visitor: no friendly name, and every sighting falls within
    GUEST_DAYS of the first. Naming it, or it coming back later, ends that."""
    if (row.get("Device") or "").strip():
        return False
    try:
        first = dt.date.fromisoformat((row.get("FirstSeen") or "")[:10])
        last = dt.date.fromisoformat((row.get("LastSeen") or "")[:10])
    except ValueError:
        return False
    return (last - first).days < GUEST_DAYS


# --------------------------------------------------------------------------- #
# reports
# --------------------------------------------------------------------------- #
def link_class(link):
    """Collapse the router's connection medium into Wired / Wireless."""
    l = (link or "").lower()
    if "ethernet" in l or "eth" in l:
        return "Wired"
    if "wi-fi" in l or "wifi" in l or "wlan" in l or "ghz" in l:
        return "Wireless"
    return ""


def band(link):
    """Extract the radio band (or Ethernet) from the router's connection medium:
    '2.4 GHz' / '5 GHz' / '6 GHz' / 'Ethernet' / 'Wi-Fi' / ''."""
    l = (link or "").lower()
    if "ethernet" in l or "eth" in l:
        return "Ethernet"
    m = re.search(r"(2\.4|5|6)\s*ghz", l)
    if m:
        return m.group(1) + " GHz"
    if "wi-fi" in l or "wifi" in l or "wlan" in l:
        return "Wi-Fi (band?)"
    return ""


# --------------------------------------------------------------------------- #
# OUI vendor lookup (offline, via nmap's prefix database)
# --------------------------------------------------------------------------- #
_OUI_DB = None


def _oui_db():
    """Load {6-hex-prefix: vendor}. Prefer the bundled gzip (works without nmap
    installed); fall back to a system nmap-mac-prefixes file."""
    global _OUI_DB
    if _OUI_DB is not None:
        return _OUI_DB
    _OUI_DB = {}
    import glob

    def _ingest(lines):
        for line in lines:
            m = re.match(r"([0-9A-Fa-f]{6})\s+(.+)", line)
            if m:
                _OUI_DB[m.group(1).upper()] = m.group(2).strip()

    bundled = os.path.join(HERE, "data", "oui-prefixes.txt.gz")
    if os.path.exists(bundled):
        try:
            with gzip.open(bundled, "rt", encoding="utf-8", errors="replace") as f:
                _ingest(f)
            if _OUI_DB:
                return _OUI_DB
        except OSError:
            pass
    cands = (glob.glob("/opt/homebrew/Cellar/nmap/*/share/nmap/nmap-mac-prefixes")
             + ["/opt/homebrew/share/nmap/nmap-mac-prefixes",
                "/usr/local/share/nmap/nmap-mac-prefixes",
                "/usr/share/nmap/nmap-mac-prefixes"])
    path = next((p for p in cands if os.path.exists(p)), None)
    if path:
        with open(path, encoding="utf-8", errors="replace") as f:
            _ingest(f)
    return _OUI_DB


def is_local_admin_mac(mac):
    """True if the MAC is locally-administered (randomized/private — no real OUI)."""
    try:
        return bool(int(mac[:2], 16) & 0x2)
    except (ValueError, IndexError):
        return False


def oui_lookup(mac):
    """Manufacturer for a MAC via OUI, or '' (randomized MACs have no real OUI)."""
    if not mac or is_local_admin_mac(mac):
        return ""
    return _oui_db().get(mac.replace(":", "")[:6].upper(), "")


def enrich_vendors(master):
    """Fill a blank Vendor from the MAC's OUI. Returns how many were filled."""
    n = 0
    for row in master.values():
        if not row["Vendor"]:
            v = oui_lookup(row["MAC"])
            if v:
                row["Vendor"] = v
                n += 1
    return n


# --------------------------------------------------------------------------- #
# new-device detection / event log
# --------------------------------------------------------------------------- #
_COMPACTED = [None]           # the day prune_events last trimmed old flaps


def prune_events():
    """Drop events older than EVENTS_RETENTION_DAYS so the log stays bounded,
    and once a day the flaps older than EVENTS_DETAIL_DAYS (status.py).
    Rows with an unparseable timestamp are kept (fail-safe)."""
    if not os.path.exists(EVENTS_LOG) or EVENTS_RETENTION_DAYS <= 0:
        return
    cutoff = dt.date.today() - dt.timedelta(days=EVENTS_RETENTION_DAYS)
    try:
        # It runs after every scan. The file is oldest first: when its first
        # event is recent enough and today's trim is done, don't read the rest.
        if EVENTS_DETAIL_DAYS <= 0 or _COMPACTED[0] == dt.date.today().isoformat():
            with open(EVENTS_LOG, newline="") as f:
                f.readline()
                first = f.readline()[:10]
            try:
                if dt.date.fromisoformat(first) >= cutoff:
                    return
            except ValueError:
                pass                     # unreadable: go through them all
        with open(EVENTS_LOG, newline="") as f:
            rows = list(csv.reader(f, delimiter=";"))
    except OSError:
        return
    if len(rows) < 2:
        return
    header, data = rows[0], rows[1:]
    kept = []
    for r in data:
        try:
            keep = dt.date.fromisoformat(r[0][:10]) >= cutoff
        except (ValueError, IndexError):
            keep = True
        if keep:
            kept.append(r)
    today = dt.date.today().isoformat()
    if EVENTS_DETAIL_DAYS > 0 and _COMPACTED[0] != today:
        import status
        _COMPACTED[0] = today
        kept = status.compact_flaps(kept, dt.datetime.now() - dt.timedelta(days=EVENTS_DETAIL_DAYS))
    if len(kept) != len(data):
        out = io.StringIO()
        w = csv.writer(out, delimiter=";")
        w.writerow(header)
        w.writerows(kept)
        store.write_text(EVENTS_LOG, out.getvalue())


def log_events(rows, kind="join"):
    """Append device events to events.csv (append-only history of joins,
    updates, leaves and comebacks)."""
    if not rows:
        return
    newfile = not os.path.exists(EVENTS_LOG)
    ts = now_stamp()
    with open(EVENTS_LOG, "a", newline="") as f:
        w = csv.writer(f, delimiter=";")
        if newfile:
            w.writerow(["Timestamp", "Event", "MAC", "IP", "Vendor",
                        "Hostname", "Band", "Device", "Source"])
        for r in rows:
            w.writerow([ts, kind, r["MAC"], r["IP"], r["Vendor"], r["Hostname"],
                        band(r["Link"]), r["Device"], r["Source"]])


_NOTIFY_WARNED = set()


def notify(title, message):
    """Best-effort macOS Notification Center banner. Where it can't work (not
    a Mac, or notifications refused) it says so once, then stays quiet."""
    if sys.platform != "darwin":
        if "platform" not in _NOTIFY_WARNED:
            _NOTIFY_WARNED.add("platform")
            warn("notifications need macOS; on this machine use --email")
        return
    try:
        msg = message.replace('"', "'").replace("\\", "")
        ttl = title.replace('"', "'")
        r = subprocess.run(
            ["osascript", "-e",
             f'display notification "{msg}" with title "{ttl}" sound name "Submarine"'],
            capture_output=True, text=True, timeout=5)
        failed = r.returncode and (r.stderr.strip() or f"exit {r.returncode}")
    except (OSError, subprocess.SubprocessError) as e:
        failed = str(e)
    if failed and "osascript" not in _NOTIFY_WARNED:
        _NOTIFY_WARNED.add("osascript")
        warn(f"notification not shown: {failed[:200]}")


def report_presence(master, before_status):
    """Log 'leave' (was online, not seen now) and 'back' (was offline or
    defunct, online now) events for known MACs; returns (left, back).
    before_status: {MAC: Status} captured before this run's merge."""
    left = [r for m, r in master.items()
            if before_status.get(m) == "online" and r["Status"] != "online"]
    back = [r for m, r in master.items()
            if before_status.get(m) in ("offline", "defunct") and r["Status"] == "online"]
    log_events(left, kind="leave")
    log_events(back, kind="back")
    for sign, rows in (("-", left), ("+", back)):
        for r in rows:
            print(f"    {sign} {(r['IP'] or '(no ip)'):15} {r['MAC']}  "
                  f"{'left' if sign == '-' else 'back'}  {r['Device'] or r['Hostname'] or r['Vendor'] or ''}")
    return left, back


# What identifies a known device on the wire; a change in one is worth an
# email, unlike a battery device dozing off and waking up again. Not Vendor:
# a MAC's maker never changes, only how a source spells it.
DETAIL_FIELDS = ("IP", "Hostname")


def detail_snapshot(rows):
    """{MAC: (IP, Hostname)} before a merge, for report_changes."""
    return {m: tuple(r[f] for f in DETAIL_FIELDS) for m, r in rows.items()}


def report_changes(master, before_detail):
    """Known MACs whose IP or hostname changed this run (merge never
    blanks them, so a device going quiet is not a change). Logs 'update'
    events; returns {MAC: {field: (old, new)}}."""
    changes = {}
    for mac, was in before_detail.items():
        r = master.get(mac)
        if r is None:
            continue
        diff = {f: (old, r[f]) for f, old in zip(DETAIL_FIELDS, was)
                if r[f] and r[f] != old}
        if diff:
            changes[mac] = diff
    log_events([master[m] for m in changes], kind="update")
    for mac, diff in changes.items():
        print(f"    ~ {mac}  " + ", ".join(f"{f} {o or '-'} -> {n}" for f, (o, n) in diff.items()))
    return changes


def long_absent(back, before_seen, days=STALE_DAYS):
    """{MAC: LastSeen before this run} for comebacks not seen in `days`+ days
    ('' = never seen live), the ones worth an email."""
    today = dt.date.today()
    out = {}
    for r in back:
        was = before_seen.get(r["MAC"], "")
        try:
            gone = (today - dt.date.fromisoformat(was)).days
        except ValueError:
            gone = days
        if gone >= days:
            out[r["MAC"]] = was
    return out


def verify_live(rows, wait=3):
    """Scan sightings whose IP answers a ping now count as online. The ARP cache
    keeps a departed device for ~20 minutes, so without this a 'leave' is
    seen that late; a device that ignores pings reads as away. One that
    doesn't answer comes back as an IP hint (online False, hint True): the
    cache still says which IP its MAC has, which is how a sleepy camera or
    sensor that never answers a ping gets its new address recorded."""
    flag = "-t" if sys.platform == "darwin" else "-W"
    procs = [(s, subprocess.Popen(["ping", "-c", "2", flag, str(wait), s["ip"]],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
             for s in rows if s.get("ip")]
    return [s if p.wait() == 0 else dict(s, online=False, hint=True) for s, p in procs]


# Email alerts: SMTP settings live in the Keychain (service netinv-cloud-email),
# set with `netinv set-email`. Gmail needs an app password, not the login one.
# With no password stored, mail goes out through Mail.app's own account instead.
EMAIL_FIELDS = [("smtp_host", False, "SMTP server (Gmail: smtp.gmail.com)"),
                ("smtp_port", False, "SMTP port (587 = STARTTLS, 465 = SSL)"),
                ("username", False, "SMTP login (your email address)"),
                ("password", True, "SMTP password (Gmail: an app password; "
                                   "blank = send through Mail.app)"),
                ("to", False, "Send alerts to (email address)")]
# Optional: the From address when it isn't the login (betty.aspl.net's
# submission login netinventory@localdomain sends as netinventory@aspl.net).
EMAIL_OPTIONAL = [("from", False, "Send as (blank = the SMTP login)")]


def email_settings():
    """Whatever email fields are stored, missing ones as None."""
    import connectors
    return {f: connectors.kc_get("email", f) for f, _s, _p in EMAIL_FIELDS + EMAIL_OPTIONAL}


def email_ready():
    """Whether this copy can send email on its own (a full SMTP login)."""
    try:
        s = email_settings()
    except Exception:  # noqa: BLE001
        return False
    return all(s.get(f) for f, _s, _p in EMAIL_FIELDS)


# Arguments go in as argv, never spliced into the script, so a device name with
# quotes in it cannot break (or inject into) the AppleScript.
MAIL_APP_SCRIPT = """on run argv
  set {theSubject, theBody, theTo, theFrom} to argv
  tell application "Mail"
    set m to make new outgoing message with properties {subject:theSubject, content:theBody, visible:false}
    if theFrom is not "" then set sender of m to theFrom
    tell m to make new to recipient at end of to recipients with properties {address:theTo}
    send m
  end tell
end run"""


def send_via_mail_app(subject, body, to, sender=""):
    """Hand one message to Mail.app, which sends it with an account it already
    has. Returns (ok, message); never raises."""
    if sys.platform != "darwin":
        return False, "Mail.app is macOS only"
    try:
        r = subprocess.run(["osascript", "-", subject, body, to, sender or ""],
                           input=MAIL_APP_SCRIPT, capture_output=True, text=True,
                           timeout=60)
    except Exception as e:  # noqa: BLE001
        return False, f"Mail.app: {e}"
    if r.returncode != 0:
        return False, f"Mail.app: {(r.stderr or r.stdout).strip()}"
    return True, "sent via Mail.app"


def event_email(events, room_of=None, changes=None, away=None):
    """(subject, body) for one poll's events: [(kind, row)], kind in
    join/return/update/back/leave. room_of: {Device: Room} from home.csv;
    changes: {MAC: {field: (old, new)}} from report_changes;
    away: {MAC: LastSeen before} from long_absent."""
    room_of = room_of or {}
    changes = changes or {}
    away = away or {}
    word = {"join": "joined (new)", "return": f"back after {STALE_DAYS}+ days",
            "update": "changed", "back": "came online", "leave": "went offline"}
    counts = {k: sum(1 for e, _ in events if e == k) for k in word}
    subject = "netinventory: " + ", ".join(f"{n} {word[k]}" for k, n in counts.items() if n)
    lines = [f"Network changes at {now_stamp()}", ""]
    for kind, r in events:
        lines += [f"{word[kind].upper()}: {r['Device'] or r['Hostname'] or '(unnamed device)'}",
                  f"  Time:     {now_stamp()}",
                  f"  MAC:      {r['MAC']}",
                  f"  IP:       {r['IP'] or '-'}",
                  f"  Room:     {room_of.get(r['Device'], '') or '-'}",
                  f"  Vendor:   {r['Vendor'] or '-'}",
                  f"  Hostname: {r['Hostname'] or '-'}",
                  f"  Link:     {r['Link'] or '-'}   First seen: {r['FirstSeen'] or '-'}"]
        if r["MAC"] in away:
            lines.append(f"  Last seen before: {away[r['MAC']] or 'never'}")
        if PUBLIC_URL:
            lines.append(f"  Open:     {PUBLIC_URL}/?device={r['MAC']}"
                         + ("   (name it, pick its room and owner)" if not r["Device"] else ""))
        lines += [f"  Changed:  {f} {o or '-'} -> {n}"
                  for f, (o, n) in changes.get(r["MAC"], {}).items()]
        lines.append("")
    return subject, "\n".join(lines)


def send_email(subject, body, c=None):
    """Send one plain-text email: SMTP when a full login is stored, otherwise
    (or when SMTP fails) through Mail.app. Returns (ok, message); never
    raises, so a mail outage cannot stop a watch."""
    if c is None:                       # Email alerts' Runs on (the Sources page)
        mode, node = mail_route()
        if mode == "off":
            return False, "email alerts are turned off on the Sources page"
        if mode == "queue":
            queue_mail(subject, body)
            return True, f"queued for {node_label(node) if node else 'later'}"
    s = c or email_settings()
    if not s.get("to"):
        return False, "email not configured; run: netinv set-email"
    if all(s.get(f) for f, _s, _p in EMAIL_FIELDS):
        ok, msg = send_smtp(subject, body, s)
        if ok:
            return ok, msg
        ok, mail_msg = send_via_mail_app(subject, body, s["to"], s.get("from") or s.get("username"))
        return ok, (f"{mail_msg} (SMTP failed: {msg})" if ok
                    else f"SMTP: {msg}; {mail_msg}")
    return send_via_mail_app(subject, body, s["to"], s.get("from") or s.get("username"))


# --------------------------------------------------------------------------- #
# Email alerts as a source: one copy sends them all, or each its own
# --------------------------------------------------------------------------- #
OUTBOX = os.path.join(DATA_DIR, "outbox.csv")
OUTBOX_FIELDS = ("Id", "Created", "Node", "To", "Subject", "Body", "Tries", "Error")
OUTBOX_KEEP_H = 72                       # undelivered mail older than this is dropped
_MAIL_QUEUED = [False]                   # this process queued mail: sync soon


def mail_route():
    """(mode, node) for mail written on this copy: ('direct', '') each copy
    sends its own (no Email alerts row); ('off', '') nothing is sent;
    ('send', NODE) this copy sends everyone's; ('queue', node) hand it to
    node, or hold it while Email alerts is paused."""
    import sources
    row = sources.load(SOURCES_CSV).get("email")
    if not row:
        return "direct", ""
    st = sources.state(row)
    if st == "off":
        return "off", ""
    node = (row.get("RunsOn") or "").strip()
    if not node:
        return ("direct", "") if st == "on" else ("queue", "")
    if st == "on" and node == NODE:
        return "send", NODE
    return "queue", node


def can_send_email():
    """Whether mail written here reaches someone: queued for the mailer, or
    sent from here with a full SMTP login."""
    mode, _node = mail_route()
    return mode == "queue" or (mode in ("direct", "send") and email_ready())


@store.locked
def queue_mail(subject, body):
    """Leave one message in outbox.csv (synced) for the copy that sends."""
    import secrets
    rows = store.read_rows(OUTBOX, OUTBOX_FIELDS)
    # the recipient set on the copy that wrote it: the sending copy's own
    # settings (which website editors can change) don't redirect it
    rows.append({"Id": secrets.token_hex(8), "Created": now_stamp().replace(" ", "T"),
                 "Node": NODE, "To": (email_settings().get("to") or "")[:200],
                 "Subject": _one_line(subject)[:300], "Body": str(body)[:20000],
                 "Tries": "0", "Error": ""})
    store.write_rows(OUTBOX, OUTBOX_FIELDS, rows[-500:])
    _MAIL_QUEUED[0] = True


def outbox_pass():
    """On the copy that sends (or, when each sends its own, for mail this
    copy queued earlier): send what's waiting in outbox.csv, drop what's
    been undeliverable for OUTBOX_KEEP_H hours. Returns how many went."""
    rows = store.read_rows(OUTBOX, OUTBOX_FIELDS)
    if not rows:
        return 0
    mode, _node = mail_route()
    if mode == "send":
        mine = {r["Id"] for r in rows}
    elif mode == "direct":
        mine = {r["Id"] for r in rows if r["Node"] == NODE}
    else:
        return 0
    if not mine:
        return 0
    if not email_ready():
        source_ok("email", False, message=f"{len(mine)} waiting; no SMTP login on "
                                          f"{node_label(NODE)}")
        return 0
    s = email_settings()
    cut = (dt.datetime.now() - dt.timedelta(hours=OUTBOX_KEEP_H)).isoformat(timespec="seconds")
    gone, changed, last_err = set(), {}, ""
    for r in rows:
        if r["Id"] not in mine:
            continue
        if r["Created"] < cut:
            warn(f"email: dropped undeliverable \"{r['Subject']}\" from {r['Created']}")
            gone.add(r["Id"])
            continue
        # Only the copies themselves write outbox.csv (no page or app call
        # does), so its recipient is theirs; still, one plain address or
        # this copy's own setting, never a list someone slipped in.
        to = (r.get("To") or "").strip()
        if not re.fullmatch(r"[^@\s,;<>\"']+@[^@\s,;<>\"']+\.[^@\s,;<>\"']+", to):
            to = s.get("to")
        ok, msg = send_smtp(r["Subject"], r["Body"], dict(s, to=to))
        if ok:
            gone.add(r["Id"])
        else:
            last_err = msg
            changed[r["Id"]] = dict(r, Tries=str(int(r["Tries"] or 0) + 1), Error=msg[:200])
    # re-read: mail queued meanwhile stays
    with store.LOCK:
        now_rows = store.read_rows(OUTBOX, OUTBOX_FIELDS)
        store.write_rows(OUTBOX, OUTBOX_FIELDS, [changed.get(r["Id"], r) for r in now_rows
                                                 if r["Id"] not in gone])
    sent = len(gone) - sum(1 for i in gone if i in changed)
    source_ok("email", not last_err, count=sent,
              message=last_err[:200] if last_err else f"{sent} sent from the outbox")
    return sent


EMAIL_SEEN = os.path.join(DATA_DIR, ".email_settings_seen")   # this copy's, never synced


def email_change_pass():
    """On the scanner: when Email alerts' settings change (Sent by, off,
    paused), say so straight from this Mac's own login, so a change made
    elsewhere, say to send everything through the website, or to stop,
    can't go unnoticed. The first time it only remembers."""
    import sources
    row = sources.load(SOURCES_CSV).get("email") or {}
    sig = "|".join(row.get(k, "") for k in ("Enabled", "PausedUntil", "RunsOn"))
    try:
        with open(EMAIL_SEEN) as f:
            seen = f.read()
    except OSError:
        seen = None
    if seen == sig:
        return False
    store.write_text(EMAIL_SEEN, sig)
    if seen is None:
        return False
    mode, node = mail_route()
    now_is = {"off": "turned off: no email is sent",
              "direct": "each copy sends its own",
              "send": "this Mac sends everyone's",
              "queue": f"sent by {node_label(node)}" if node else "paused: held until resumed"}[mode]
    body = (f"Email alerts were changed on the Sources page by {row.get('By') or 'someone'} "
            f"at {(row.get('Updated') or now_stamp()).replace('T', ' ')}: {now_is}.\n\n"
            "If you didn't expect this, change it back on the Sources page.")
    ok, msg = send_email("netinventory: email alerts settings changed", body, c=email_settings())
    if not ok:
        warn(f"email settings notice: {msg}")
    return True


def email_check():
    """Check now for Email alerts: sign in to the SMTP server and leave,
    sending nothing."""
    s = email_settings()
    if not email_ready():
        mode, node = mail_route()
        source_ok("email", mode == "queue", message=(
            f"mail here goes to {node_label(node)}" if mode == "queue" and node else
            f"no SMTP login on {node_label(NODE)}"))
        return
    try:
        with smtp_connect(s) as server:
            server.login(s["username"], s["password"])
        source_ok("email", True, message=f"signed in to {s['smtp_host']}; nothing sent")
    except Exception as e:  # noqa: BLE001
        source_ok("email", False, message=str(e)[:200])


def _one_line(s):
    return " ".join(str(s or "").split())


def smtp_connect(c):
    """An SMTP connection, TLS on and verified, not yet signed in. On the
    website and the Pi (connectors.PUBLIC_ONLY) the server must resolve to
    public addresses only, and the connection goes to the address checked
    (a name that changes in between gets nowhere); TLS still verifies the
    name."""
    import smtplib
    import socket as _socket
    import ssl
    import connectors
    host, port = c["smtp_host"], int(c["smtp_port"])
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    addrs = connectors._public_addresses(host, port) if connectors.PUBLIC_ONLY else None

    def pinned(timeout):
        err = None
        for fam, sa in addrs:
            try:
                return _socket.create_connection(sa[:2], timeout)
            except OSError as e:
                err = e
        raise err or OSError(f"can't connect to {host}")

    if port == 465:
        class S(smtplib.SMTP_SSL):
            def _get_socket(self, h, p, timeout):
                if addrs is None:
                    return super()._get_socket(h, p, timeout)
                return self.context.wrap_socket(pinned(timeout), server_hostname=host)
        return S(host, port, context=ctx, timeout=20)

    class P(smtplib.SMTP):
        def _get_socket(self, h, p, timeout):
            return super()._get_socket(h, p, timeout) if addrs is None else pinned(timeout)
    server = P(host, port, timeout=20)
    server.starttls(context=ctx)
    return server


def send_smtp(subject, body, c):
    from email.message import EmailMessage
    try:
        msg = EmailMessage()
        msg["Subject"] = _one_line(subject)[:300]
        msg["From"], msg["To"] = c.get("from") or c["username"], c["to"]
        msg.set_content(str(body))
        with smtp_connect(c) as server:
            server.login(c["username"], c["password"])
            server.send_message(msg)
        return True, "sent"
    except Exception as e:  # noqa: BLE001  (never raises: a bad message is its own failure)
        return False, str(e)[:300]


def email_events(master, new, changes, away=None):
    """Email this poll's new devices, changed ones, and ones back after a long
    absence (nothing if none). Other leaves and comebacks are only logged:
    battery devices that sleep between check-ins would otherwise mail every poll."""
    away = away or {}
    events = ([("join", r) for r in new] + [("return", master[m]) for m in away]
              + [("update", master[m]) for m in changes])
    if not events:
        return
    import home
    room_of = {h["Device"]: h["Room"] for h in home.load_home(HOME_CSV)
               if h["Device"] and h["Room"] != home.TODO}
    ok, msg = send_email(*event_email(events, room_of, changes, away))
    (log if ok else error)(f"email: {msg}")


def cmd_set_email(args):
    import getpass
    import connectors
    for field, is_secret, prompt in EMAIL_FIELDS:
        val = getpass.getpass(f"{prompt}: ") if is_secret else input(f"{prompt}: ").strip()
        if not val and field == "password":
            connectors.kc_delete("email", field)    # no SMTP login: use Mail.app
            continue
        if not val:
            print(f"  aborted: '{field}' empty")
            return
        connectors.kc_set("email", field, val)
    for field, _s, prompt in EMAIL_OPTIONAL:
        val = input(f"{prompt}: ").strip()
        if val:
            connectors.kc_set("email", field, val)
        else:
            connectors.kc_delete("email", field)
    print("  stored email settings in Keychain; sending a test…")
    ok, msg = send_email("netinventory: test alert", "Email alerts are set up.")
    print(f"  {'ok' if ok else 'FAILED'}: {msg}")


def report_new(master, before_macs, do_notify=False):
    """Print, log, and optionally notify about MACs not present before this run."""
    new = [master[m] for m in master if m not in before_macs]
    if not new:
        return new
    log_events(new, kind="join")
    print(f"\n  *** {len(new)} NEW device(s) joined the network ***")
    for r in new:
        print(f"    + {(r['IP'] or '(no ip)'):15} {r['MAC']}  "
              f"{(band(r['Link']) or '—'):9} {(r['Vendor'][:24] or '?'):24} "
              f"{r['Hostname'] or r['Device'] or ''}")
    if do_notify:
        for r in new:
            label = r["Device"] or r["Hostname"] or r["Vendor"] or r["MAC"]
            if CARRIED_NOTE in (r.get("Notes") or ""):
                # its name is a guess from the network name it sent: say so
                label = f"new address claiming to be {label}"
            notify("New device on network", f"{label} ({r['IP'] or r['MAC']})")
    print(f"  logged to {EVENTS_LOG}")
    return new


# --------------------------------------------------------------------------- #
# alert-rule engine  (pure: evaluate rules over the inventory)
# --------------------------------------------------------------------------- #
ALERT_RULES = [
    ("unknown-online", "high",
     "Unidentified device online (no vendor, unnamed)",
     lambda r: r["Status"] == "online" and not r["Vendor"] and not r["Device"]),
    ("new-today", "high", "Device first seen today",
     lambda r: (r.get("FirstSeen") or "")[:10] == dt.date.today().isoformat()),
    ("unnamed-online", "med", "Online device with no friendly name",
     lambda r: r["Status"] == "online" and not r["Device"]),
    ("named-offline", "low", "Known device is offline",
     lambda r: bool(r["Device"]) and r["Status"] in ("offline", "defunct")),
    ("weak-signal", "med", "Weak Wi-Fi signal (<= -75 dBm) — drops/DHCP failures likely",
     lambda r: r["Status"] == "online" and signal_class(rssi_of(r)) == "weak"),
]


def evaluate_alerts(master, rules=ALERT_RULES):
    """Return alert dicts for rows matching each rule. Pure and testable."""
    out = []
    for r in master.values():
        for rid, sev, desc, pred in rules:
            try:
                if pred(r):
                    out.append({
                        "rule": rid, "severity": sev, "desc": desc,
                        "device": r["Device"] or r["Hostname"] or "(unnamed)",
                        "mac": r["MAC"], "ip": r["IP"], "band": band(r["Link"]),
                        "rssi": rssi_of(r),
                    })
            except Exception:  # noqa: BLE001
                pass
    order = {"high": 0, "med": 1, "low": 2}
    return sorted(out, key=lambda a: order.get(a["severity"], 9))


def signal_class(rssi):
    """Bucket a Wi-Fi RSSI (dBm) into good / fair / weak for at-a-glance UI.
    None (wired or unknown) -> ''. Thresholds follow common Wi-Fi guidance:
    >= -67 solid, -68..-74 usable, <= -75 marginal (drops, slow DHCP)."""
    if rssi is None:
        return ""
    if rssi >= -67:
        return "good"
    if rssi >= -74:
        return "fair"
    return "weak"


def rssi_of(row):
    """Parse a master row's stored RSSI ('-80') into an int, or None if the
    device has no Wi-Fi signal reading (wired / never reported)."""
    v = str(row.get("RSSI", "")).strip()
    return int(v) if v.lstrip("-").isdigit() else None


def rssi_label(rssi):
    """Human 'RSSI dBm (bucket)' for reports, or '' when absent."""
    if rssi is None:
        return ""
    sc = signal_class(rssi)
    return f"{rssi} dBm ({sc})" if sc else f"{rssi} dBm"


def group_rssi(rows):
    """Weakest (lowest) RSSI across a device's rows, or None if none are Wi-Fi.
    A device may span a wired + Wi-Fi NIC; the weakest link is what drops."""
    vals = [v for v in (rssi_of(r) for r in rows) if v is not None]
    return min(vals) if vals else None




def _event_index():
    """events.csv by MAC, kept in memory: {"by": {MAC: [row tuples]}, "last":
    {MAC: latest Timestamp}, "head": column names}. The file only grows at
    its end, so a later call parses just what was added. It is read whole again
    when what was last read is no longer where it was (pruned, replaced by a
    sync)."""
    ix = _EVENTS
    with _EVENTS_LOCK:
        try:
            st = os.stat(EVENTS_LOG)
            key = (EVENTS_LOG, st.st_mtime_ns, st.st_size)
            if ix.get("key") == key:
                return ix
            with open(EVENTS_LOG, "rb") as f:
                st = os.fstat(f.fileno())
                key = (EVENTS_LOG, st.st_mtime_ns, st.st_size)
                pos, mark = ix.get("pos", 0), ix.get("mark", b"")
                data = b""
                if pos and ix["key"][0] == EVENTS_LOG and st.st_size >= pos:
                    f.seek(pos - len(mark))
                    data = f.read()
                if pos and data.startswith(mark) and len(data) >= len(mark):
                    data = data[len(mark):]
                else:
                    f.seek(0)
                    data, pos, mark = f.read(), 0, b""
        except OSError:
            ix.clear()
            return {"by": {}, "last": {}, "head": []}
        # a line still being written waits for the next call
        data = data[:data.rfind(b"\n") + 1]
        rows = csv.reader(io.StringIO(data.decode("utf-8", "replace"), newline=""), delimiter=";")
        if pos:
            head, by, last = ix["head"], ix["by"], ix["last"]
        else:
            head, by, last = next(rows, []), {}, {}
        try:
            at_mac, at_ts = head.index("MAC"), head.index("Timestamp")
        except ValueError:               # not an events file
            ix.clear()
            return {"by": {}, "last": {}, "head": []}
        for r in rows:
            if len(r) <= max(at_mac, at_ts) or not r[at_mac]:
                continue
            mac, ts = norm_mac(r[at_mac]), r[at_ts]
            by.setdefault(mac, []).append(tuple(map(sys.intern, r)))
            if ts > last.get(mac, ""):
                last[mac] = ts
        ix.update(key=key, pos=pos + len(data), mark=(mark + data)[-300:], head=head,
                  by=by, last=last)
        return ix


_EVENTS, _EVENTS_LOCK = {}, threading.Lock()


def last_event_times():
    """MAC -> timestamp of its latest join/leave/update in events.csv."""
    return _event_index()["last"]


_DROPS = {"key": None, "map": {}}


def drops_7d():
    """MAC -> how many times it dropped off (leave events) in the last 7
    days. Cached until events.csv (or the date) changes."""
    ix = _event_index()
    key = (ix.get("key"), dt.date.today())
    if _DROPS["key"] != key or key[0] is None:
        since = (dt.datetime.now() - dt.timedelta(days=7)).isoformat(timespec="seconds")
        m = {}
        for mac, seen in list(ix["last"].items()):
            if seen < since:
                continue                 # nothing at all in the last 7 days
            n = sum(1 for r in _rows_of(ix, mac)
                    if r.get("Event") in _DOWN_EVENTS and r["Timestamp"] >= since)
            if n:
                m[mac] = n
        _DROPS.update(key=key, map=m)
    return _DROPS["map"]


def _rows_of(ix, mac):
    """One MAC's event rows as dicts, in file order."""
    return [dict(zip(ix["head"], r)) for r in list(ix["by"].get(mac, ()))]


def gateway_refresh(master, creds):
    """A gateway read for what only it knows: each Wi-Fi client's signal,
    link and name. Presence is left to the scan (the gateway lists pod
    clients as offline). Appends signal_history.csv. Returns how many
    known devices it refreshed."""
    return apply_gateway_rows(master, router_scan(*creds))


def apply_gateway_rows(master, rows):
    """The gateway's client list (router_scan, here or on the Pi) into the
    inventory: signal, link and better names. Returns how many it refreshed."""
    stamp, n, hist = now_stamp(), 0, []
    for s in rows:
        row = master.get(s["mac"])
        if row is None or not s["online"]:
            continue
        n += 1
        if s.get("rssi") is not None:
            row["RSSI"] = str(s["rssi"])
            hist.append({"Time": stamp, "MAC": s["mac"], "RSSI": str(s["rssi"]), "Link": s.get("link", "")})
        row["Link"] = better(s.get("link", ""), row["Link"])
        if name_quality(s["hostname"]) > name_quality(row["Hostname"]):
            row["Hostname"] = s["hostname"].strip()
    if hist:
        append_signal(hist)
    return n


def append_signal(rows, keep_days=SIGNAL_KEEP_DAYS):
    """Add readings to signal_history.csv; once a day, drop ones older than keep_days."""
    import store
    new = not os.path.exists(SIGNAL_HISTORY)
    with open(SIGNAL_HISTORY, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=SIGNAL_FIELDS, delimiter=";", lineterminator="\n")
        if new:
            w.writeheader()
        w.writerows(rows)
    marker = SIGNAL_HISTORY + ".pruned"
    today = dt.date.today().isoformat()
    try:
        done = open(marker).read().strip() == today
    except OSError:
        done = False
    if not done:
        cut = (dt.datetime.now() - dt.timedelta(days=keep_days)).isoformat(timespec="seconds")
        kept = [r for r in store.read_rows(SIGNAL_HISTORY, SIGNAL_FIELDS) if r["Time"] >= cut]
        store.write_rows(SIGNAL_HISTORY, SIGNAL_FIELDS, kept)
        with open(marker, "w") as f:
            f.write(today)


def signal_of(mac, since):
    """[[time, rssi]] for one MAC since `since` (ISO), oldest first."""
    import store
    mac = norm_mac(mac)
    out = []
    for r in store.read_rows(SIGNAL_HISTORY, SIGNAL_FIELDS):
        if r["MAC"] == mac and r["Time"] >= since:
            try:
                out.append([r["Time"], int(r["RSSI"])])
            except ValueError:
                pass
    return out


def last_seen_at(row, events):
    """When the device was last seen, to the minute where the join history
    knows it ('YYYY-MM-DDTHH:MM:SS'); else LastSeen's date."""
    ts, day = events.get(row["MAC"].upper(), ""), row.get("LastSeen", "")
    return day if day > ts[:10] else (ts or day)


def board_last_seen(board, master):
    """Give each room-board device its last_seen_at: the latest of its MACs'
    (a hub-linked sensor's are the hub's)."""
    events = last_event_times()
    by_mac = {r["MAC"].upper(): r for r in master.values() if r.get("MAC")}
    for d in board["devices"]:
        seen = [(last_seen_at(by_mac[m.upper()], events), m)
                for m in d.get("macs", []) if m.upper() in by_mac]
        d["last_seen_at"], d["last_mac"] = max(seen, default=("", ""))
    return board


def home_by_mac(master):
    """{MAC: (home name, room)} from the Rooms board (home.board), so every
    page calls a device what the Rooms and Batteries pages call it."""
    import home
    out = {}
    try:
        b = home.board(list(master.values()), home.load_rooms(ROOMS_CSV), home.load_home(HOME_CSV),
                       home.load_types(TYPES_CSV), home.load_apps(APPS_CSV))
    except Exception as e:  # noqa: BLE001  (a bad home.csv must not take Devices down)
        warn(f"home names for devices: {e}")
        return out
    for d in b.get("devices", []):
        room = "" if d.get("room") in ("", home.TODO) else d.get("room", "")
        for mac in d.get("macs") or []:
            out[mac.upper()] = (d.get("name") or "", room)
    return out


def api_devices(master):
    """Inventory as a list of JSON-ready dicts (sorted by IP). home_name and
    room: what the Rooms board calls the device and where it is."""
    out = []
    events = last_event_times()
    drops = drops_7d()
    homes = home_by_mac(master)
    for r in sorted(master.values(), key=lambda x: ip_key(x["IP"])):
        d = {k: r.get(k, "") for k in FIELDS}
        d["last_seen_at"] = last_seen_at(r, events)
        d["drops_7d"] = drops.get(r["MAC"].upper(), 0)
        d["category"] = categorize(r)
        d["band"] = band(r["Link"])
        d["link_class"] = link_class(r["Link"])
        rssi = rssi_of(r)
        d["rssi"] = rssi
        d["signal"] = signal_class(rssi)
        d["guest"] = is_guest(r)
        d["home_name"], d["room"] = homes.get(r["MAC"].upper(), ("", ""))
        out.append(d)
    return out


def api_summary(master):
    """Rollup counts for a dashboard."""
    devs = list(master.values())

    def tally(fn):
        c = {}
        for r in devs:
            k = fn(r) or "unknown"
            c[k] = c.get(k, 0) + 1
        return c

    return {
        "total": len(devs),
        "online": sum(1 for r in devs if r["Status"] == "online"),
        "unnamed": sum(1 for r in devs if not r["Device"]),
        "guests": sum(1 for r in devs if r["Status"] != "defunct" and is_guest(r)),
        "by_status": tally(lambda r: r["Status"]),
        "by_band": tally(lambda r: band(r["Link"]) or "unknown"),
        "by_category": tally(categorize),
    }


def device_history(query):
    """Join-history rows from events.csv for a device (match MAC or name)."""
    if not os.path.exists(EVENTS_LOG):
        return []
    q = query.lower()
    out = []
    with open(EVENTS_LOG, newline="") as f:
        rows = list(csv.DictReader(f, delimiter=";"))
    for r in rows:
        hay = " ".join(str(v) for v in r.values()).lower()
        if q in hay:
            out.append(r)
    return out


# What /api/events answers with unless asked for more: the app polls it every
# 15 s and shows this many, and the whole history runs to megabytes.
EVENTS_SHOWN = 200


def recent_events(limit=EVENTS_SHOWN):
    """The last `limit` rows of events.csv, oldest first (0 = all of them),
    read from the end of the file so the cost doesn't grow with the history."""
    if limit <= 0:
        return device_history("")
    try:
        with open(EVENTS_LOG, "rb") as f:
            head = f.readline()
            start, size = f.tell(), f.seek(0, os.SEEK_END)
            span = limit * 200
            while True:
                at = max(start, size - span)
                f.seek(at)
                lines = f.read(size - at).splitlines()
                if at > start:
                    lines = lines[1:]    # most likely cut in the middle
                if at == start or len(lines) >= limit:
                    break
                span *= 2
    except OSError:
        return []
    text = [b.decode("utf-8", "replace") for b in [head.rstrip(b"\r\n"), *lines[-limit:]]]
    return list(csv.DictReader(text, delimiter=";"))


# Which logged events put a device on the network and which take it off.
_UP_EVENTS = ("join", "back", "online")
_DOWN_EVENTS = ("leave", "offline")


def events_by_mac(macs):
    """{MAC: its events.csv rows, oldest first} for these MACs."""
    ix = _event_index()
    return {m: sorted(_rows_of(ix, m), key=lambda r: r.get("Timestamp") or "")
            for m in {norm_mac(m) for m in macs}}


def online_spans(events, status, start):
    """A device's online periods [[start, end|None]] from `start` on, from its
    events (oldest first); status (its current one) settles a device with
    no events at all."""
    def when(r):
        try:
            return dt.datetime.fromisoformat(r["Timestamp"])
        except (KeyError, TypeError, ValueError):
            return None

    moves = [(when(r), r["Event"]) for r in events
             if r.get("Event") in _UP_EVENTS + _DOWN_EVENTS and when(r)]
    before = [e for t, e in moves if t < start]
    inside = [(t, e) for t, e in moves if t >= start]
    if before:
        up = before[-1] in _UP_EVENTS
    elif inside:
        up = inside[0][1] in _DOWN_EVENTS          # its first move tells what it was
    else:
        up = status == "online"
    spans, opened = [], (start if up else None)
    for t, e in inside:
        if e in _UP_EVENTS and opened is None:
            opened = t
        elif e in _DOWN_EVENTS and opened is not None:
            spans.append([opened, t])
            opened = None
    if opened is not None:
        spans.append([opened, None])
    return spans


def api_people(master, days=7, now=None):
    """GET /api/people: each person, home or away and since when, their
    devices, and their merged online periods over `days` days. A MAC whose
    name was only carried over (unconfirmed) doesn't count."""
    import home
    import people
    now = now or dt.datetime.now().replace(microsecond=0)
    start = now - dt.timedelta(days=days)
    rows = people.load(PEOPLE_CSV)
    by_name = {}
    for r in master.values():
        if r["Device"] and CARRIED_NOTE not in (r.get("Notes") or ""):
            by_name.setdefault(home.same_name(r["Device"]).lower(), []).append(r)
    macs_of = {p["Device"]: by_name.get(home.same_name(p["Device"]).lower(), []) for p in rows}
    evs = events_by_mac([m["MAC"] for p in rows if p["Presence"] == "yes" for m in macs_of[p["Device"]]])
    events = last_event_times()
    iso = lambda t: t.isoformat(timespec="seconds") if t else None   # noqa: E731
    ha = ha_trackers()
    out = []
    for person in people.persons(rows):
        devs, spans = [], []
        for p in (x for x in rows if x["Person"] == person):
            ms = macs_of[p["Device"]]
            devs.append({"device": p["Device"], "presence": p["Presence"] == "yes",
                         "status": "online" if any(m["Status"] == "online" for m in ms)
                         else (ms[0]["Status"] if ms else ""),
                         "last_seen_at": max((last_seen_at(m, events) for m in ms), default=""),
                         "macs": [m["MAC"] for m in ms],
                         "category": categorize(ms[0]) if ms else ""})
            if p["Presence"] == "yes":
                for m in ms:
                    spans += [tuple(s) for s in online_spans(evs.get(m["MAC"], []), m["Status"], start)]
        merged = people.merge_spans(spans, now)
        home_now, since = people.state(merged, now)
        # A phone asleep on Wi-Fi is still home if Home Assistant's tracker
        # says so, unless Wi-Fi hasn't seen them for HA_TRUST_H (a tracker
        # stuck on "home" for days).
        trk = [ha[k] for d in devs if d["presence"]
               and (k := home.same_name(d["device"]).lower()) in ha]
        for d in devs:
            t = ha.get(home.same_name(d["device"]).lower())
            if t:
                d["ha"] = t.get("state", "")
        last_end = merged[-1][1] if merged else None
        if (not home_now and last_end and any(t.get("state") == "home" for t in trk)
                and (now - last_end).total_seconds() <= HA_TRUST_H * 3600):
            home_now, since = True, merged[-1][0]
            merged[-1] = (merged[-1][0], None)
        out.append({"person": person, "home": home_now, "since": iso(since),
                    "tracked": any(d["presence"] for d in devs), "devices": devs,
                    "spans": [[iso(a), iso(b)] for a, b in merged], "days": days, "now": iso(now)})
    return out


HA_TRUST_H = 12


def ha_trackers():
    """{device name (same_name, lower): {state, changed}} from ha_presence.json."""
    import home
    import status
    d = status.load_json(HA_PRESENCE).get("trackers") or {}
    return {home.same_name(k).lower(): v for k, v in d.items() if isinstance(v, dict)}


def ha_presence_pass():
    """Home Assistant's companion-app trackers -> ha_presence.json."""
    import connectors
    c = connectors.creds("ha")
    if c is None:
        return None
    try:
        states, ents, devs, areas = connectors.ha_call(
            c, [{"type": "get_states"}, {"type": "config/entity_registry/list"},
                {"type": "config/device_registry/list"}, {"type": "config/area_registry/list"}],
            timeout=30)
    except Exception as e:  # noqa: BLE001
        source_ok("ha-presence", False, message=str(e))
        return None
    devices, integrations = connectors.ha_devices(states, ents, devs, areas)

    def local(s):
        try:
            return dt.datetime.fromisoformat(s).astimezone().replace(
                tzinfo=None, microsecond=0).isoformat()
        except (TypeError, ValueError):
            return ""
    trackers = {}
    for s in states or []:
        a = s.get("attributes") or {}
        if s.get("entity_id", "").startswith("device_tracker.") and a.get("source_type") == "gps":
            trackers[a.get("friendly_name") or s["entity_id"]] = {
                "state": s.get("state", ""), "changed": local(s.get("last_changed")),
                "updated": local(s.get("last_updated"))}
    import status
    status._save(HA_PRESENCE, {"at": now_stamp().replace(" ", "T"), "trackers": trackers,
                               "devices": devices, "integrations": integrations})
    ha_integration_health(integrations)
    cut = (dt.datetime.now() - dt.timedelta(days=3)).isoformat()
    stuck = sorted(n for n, t in trackers.items() if t["updated"] and t["updated"] < cut)
    source_ok("ha-presence", True, count=len(trackers), message=(
        "no companion-app phone trackers in Home Assistant" if not trackers else
        "; ".join(f"{n} hasn't reported since {trackers[n]['updated'][:10]}" for n in stuck)
        + (": open the Home Assistant app on that phone and set its location access to "
           "Always (and Background App Refresh on)" if stuck else "")))
    return trackers


def ha_rooms_pass():
    """netinventory's rooms -> Home Assistant's areas (the ha-rooms source).

    netinventory is where a device's room is decided (home.csv, edited on
    net.aspl.net), and Home Assistant follows: every device HA has that
    ha_match() links to a home.csv row with a Room is put in that room's
    area, creating the area if HA has none (an area named after one of the
    room's rooms.csv Aliases counts). Rooms only, never names. A device
    netinventory can't match, or whose Room is blank, TODO or Roaming, is
    left as it is in HA, so a room set by hand in HA stays for those; for a
    matched device, a different area set in HA is moved back at the next
    pass. Returns the number of devices moved, None when HA isn't set up
    or can't be read."""
    import connectors
    import home
    c = connectors.creds("ha")
    if c is None:
        return None
    try:
        devices, areas = connectors.ha_registry(c)
    except Exception as e:  # noqa: BLE001
        source_ok("ha-rooms", False, message=str(e)[:300])
        return None
    master = load_master().values()
    plan = home.ha_push_plan(devices, areas, master,
                             home.load_home(HOME_CSV), home.load_rooms(ROOMS_CSV))
    plan = [{**p, "name": None} for p in plan if p["area"]]
    done = failed = 0
    made = []
    if plan:
        try:          # creating an area can fail as a whole: record it, never raise
            done, failed, made = ha_apply_plan(c, plan, create_areas=True,
                                               say=lambda s: log("ha rooms:" + s[1:]))
        except Exception as e:  # noqa: BLE001
            source_ok("ha-rooms", False, message=f"creating an area: {e}"[:300])
            return None
    matched = len(home.ha_match(devices, master))
    source_ok("ha-rooms", not failed, count=matched, message="; ".join(
        ([f"moved {done} device(s) to their netinventory room"] if done else [])
        + ([f"created area(s) {', '.join(made)}"] if made else [])
        + ([f"{failed} change(s) refused by Home Assistant (does this copy's token "
            "belong to an admin?)"] if failed else [])))
    return done


# Home Assistant integrations whose devices netinventory also reads by
# itself: while that source works, HA losing them is not an outage.
HA_READ_DIRECTLY = {"govee_ble": "ble"}


def ha_integration_health(integrations):
    """Each Home Assistant integration as a source on the Status page
    (ha/<integration>): failing when every one of its entities is
    unavailable (an expired cloud token, a dead stick), so it alerts like
    any other source after a day; ok with a count of what is down when only
    some are (an unplugged Echo). Integrations gone from HA are forgotten."""
    import health
    hl = health.load(SOURCE_HEALTH)
    off = sources_off()
    for name, n in integrations.items():
        down = n["unavailable"]
        msg = (f"all {n['entities']} entities unavailable in Home Assistant: check the "
               f"integration in Settings > Devices & services" if down == n["entities"]
               else f"{down} of {n['entities']} entities unavailable" if down else "")
        ok = down < n["entities"]
        direct = HA_READ_DIRECTLY.get(name)
        if not ok and direct and direct not in off \
                and (hl.get(direct) or {}).get("state") == "ok":
            # netinventory reads these devices itself (the Mac hears the
            # Govee thermometers that the Pi is out of Bluetooth range of)
            ok, msg = True, (f"Home Assistant can't reach these; netinventory reads them "
                             f"directly ({health.label(direct)})")
        source_ok(f"ha/{name}", ok, count=n["devices"], message=msg)
    for src in health.load(SOURCE_HEALTH):
        if src.startswith("ha/") and src[3:] not in integrations:
            health.forget(SOURCE_HEALTH, src)


def ha_device_info(mac="", name=""):
    """Home Assistant's record of one device (ha_presence.json), by MAC,
    else by name: maker, model, firmware, the hub it is behind, whether HA
    can reach it. None when HA doesn't know it."""
    import home
    import status
    devs = status.load_json(HA_PRESENCE).get("devices") or []
    if mac:
        hit = next((d for d in devs if d.get("mac") == mac), None)
        if hit:
            return hit
    key = home.same_name(name or "").lower()
    hits = [d for d in devs if key and home.same_name(d.get("name", "")).lower() == key]
    return max(hits, key=lambda d: bool(d.get("available")), default=None)   # the live copy


def names_follow(master, olds, new):
    """After devices.csv gave `new` to MACs that were called `olds`: a device
    renamed in full keeps its owner, room, type and links. One that still has
    a MAC under its old name keeps its rows, and a cleared name moves nothing."""
    import home
    gone = [o for o in dict.fromkeys(olds)
            if o and o != new and not any(r["Device"] == o for r in master.values())]
    if not new or not gone:
        return
    rows, app = home.load_home(HOME_CSV), home.load_app_rooms(APP_ROOMS_CSV)
    if any([home.follow_rename(rows, app, o, new) for o in gone]):
        home.write_csv(HOME_CSV, home.HOME_FIELDS, rows)
        if app:
            home.write_csv(APP_ROOMS_CSV, home.APP_ROOM_FIELDS, app)
    for o in gone:
        people_follow_rename(o, new)


def people_follow_rename(old, new):
    """A device renamed everywhere keeps its owner in people.csv."""
    import people
    rows = people.load(PEOPLE_CSV)
    hit = False
    for r in rows:
        if r["Device"] == old:
            r["Device"], hit = new, True
    if hit:
        people.save(PEOPLE_CSV, rows)
    return hit


def people_changes(before, after):
    """[(person, 'arrived'|'left', since)] between two api_people() answers."""
    was = {p["person"]: p["home"] for p in before}
    return [(p["person"], "arrived" if p["home"] else "left", p["since"])
            for p in after if p["tracked"] and p["person"] in was and was[p["person"]] != p["home"]]


def api_history(mac, days=30, now=None, master=None):
    """GET /api/history?mac=: one device's comings and goings.
    spans: [start, end] online periods overlapping the last `days` days (end
    None = still online); events: newest first; stats: share of the window
    online, visits begun in it, and the median visit. Times are local ISO
    stamps, as events.csv writes them."""
    mac = norm_mac(mac or "")
    if mac.count(":") != 5:
        return None
    now = now or dt.datetime.now().replace(microsecond=0)
    start = now - dt.timedelta(days=days)
    master = load_master() if master is None else master
    row = master.get(mac) or {}
    events = events_by_mac([mac]).get(mac, [])
    spans = online_spans(events, row.get("Status", ""), start)

    online = sum(((b or now) - a).total_seconds() for a, b in spans)
    visits = [((b or now) - a).total_seconds() for a, b in spans if a > start]
    visits.sort()
    median = visits[len(visits) // 2] if visits else None
    iso = lambda t: t.isoformat(timespec="seconds") if t else None   # noqa: E731
    return {
        "mac": mac,
        "device": row.get("Device") or row.get("Hostname") or "",
        "status": row.get("Status", ""), "ip": row.get("IP", ""),
        "vendor": row.get("Vendor", ""), "first_seen": row.get("FirstSeen", ""),
        "last_seen": row.get("LastSeen", ""),
        "signal": signal_of(mac, start.isoformat(timespec="seconds")),
        "last_seen_at": last_seen_at({"MAC": mac, "LastSeen": row.get("LastSeen", "")},
                                     {mac: events[-1].get("Timestamp", "")} if events else {}),
        "now": iso(now), "start": iso(start), "days": days,
        "spans": [[iso(a), iso(b)] for a, b in spans],
        "stats": {"online_pct": round(100 * online / (now - start).total_seconds(), 1),
                  "visits": len(visits), "median_visit_s": median},
        "events": [{k: r.get(k, "") for k in ("Timestamp", "Event", "IP", "Source")}
                   for r in reversed(events[-300:])],
        "ha": ha_device_info(mac, row.get("Device") or ""),
    }


# (keyword, category) ordered most- to least-specific; first hit wins.
_CATEGORY_RULES = [
    ("camera|cam |blink|wyze|hualai|raysharp|dvr|nvr|doorbell", "Camera / Security"),
    ("thermostat|ecobee|nest", "Thermostat"),
    ("garage|myq", "Garage"),
    ("lock|u-bolt|august|schlage|deadbolt", "Lock"),
    ("sprinkler|orbit|b-hyve|rachio|flume|waterguru|water", "Water / Irrigation"),
    ("solaredge|inverter|sense|energy|emporia", "Energy / Solar"),
    ("printer|epson|brother|hp |laserjet", "Printer"),
    ("obi|polycom|voip", "VoIP Phone"),
    ("roku|chromecast|apple ?tv|fire ?tv|blu-ray|onkyo|receiver|harmony| tv|tv$|television", "TV / Media"),
    ("echo|alexa|home mini|google home|homepod|sonos|speaker|nest audio", "Speaker / Voice"),
    ("hub|bridge|smartthings|hue|zigbee|z-wave|home assistant|homeassistant", "Hub / Bridge"),
    ("plug|switch|wemo|kasa|hs1|hs2|kp4|dimmer|outlet", "Smart Plug / Switch"),
    ("bulb|light|lifx|lamp", "Smart Light"),
    ("iphone|ipad|galaxy|pixel|phone|tablet|watch|-tab-|-s2\\d-", "Phone / Tablet"),
    ("macbook|mac studio|imac|mac mini|laptop|desktop|pc$|nas|qnap|synology|server", "Computer / NAS"),
    ("gateway|router|extender|repeater|access point|ap |asus|eero|orbi|xfinity", "Network"),
    ("tesla|car|vehicle|ev ", "Vehicle"),
    ("wii|xbox|playstation|ps[45]|nintendo|switch ", "Game Console"),
]


# home.csv Type (curated on the Rooms board) -> category. Types not listed
# here (custom ones from types.csv) show as their own name.
_TYPE_CATEGORY = {
    "camera": "Camera / Security", "doorbell": "Camera / Security",
    "thermostat": "Thermostat", "garage_door": "Garage", "lock": "Lock",
    "sprinkler": "Water / Irrigation", "pool": "Pool",
    "energy": "Energy / Solar", "speaker": "Speaker / Voice",
    "tv": "TV / Media", "media_player": "TV / Media",
    "hub": "Hub / Bridge", "network": "Network",
    "plug": "Smart Plug / Switch", "switch": "Smart Plug / Switch",
    "light": "Smart Light", "fan": "Appliance", "appliance": "Appliance",
    "sensor": "Sensor", "blind": "Blind / Shade",
}
# Catch-all types (phones, Macs, printers and VoIP boxes are all 'network'
# on the board): the keyword guess is finer, so these only fill in when the
# keywords find nothing.
_BROAD_TYPES = {"network", "appliance", "media_player", "energy"}
_HOME_TYPES = {"sig": None, "map": {}}


def home_entry(device):
    """(type, description) of the device's home.csv row, ('', '') if none.
    Cached on the file's mtime: categorize() runs once per device row."""
    if not device:
        return ("", "")
    import home
    try:
        sig = os.stat(HOME_CSV).st_mtime_ns
    except OSError:
        return ("", "")
    if _HOME_TYPES["sig"] != (HOME_CSV, sig):
        try:
            rows = home.load_home(HOME_CSV)
        except Exception as e:  # noqa: BLE001  (a bad home.csv must not take Devices down)
            warn(f"home types for categories: {e}")
            rows = []
        _HOME_TYPES["map"] = {home.same_name(r["Device"]):
                              (r["Type"].strip().lower(), r.get("Description", ""))
                              for r in rows if r.get("Device")}
        _HOME_TYPES["sig"] = (HOME_CSV, sig)
    return _HOME_TYPES["map"].get(home.same_name(device), ("", ""))


def home_type(device):
    """The device's Type in home.csv ('' when unlisted or still TODO)."""
    import home
    t = home_entry(device)[0]
    return "" if t in ("", home.TODO.lower()) else t


def categorize(row):
    """Device category. A specific home.csv Type (switch, sensor, hub...)
    wins; otherwise name + hostname + vendor keywords, with a broad Type
    (network, appliance...) as the fallback when no keyword matches."""
    t = home_type(row.get("Device", ""))
    by_type = _TYPE_CATEGORY.get(t, t.replace("_", " ").title()) if t else ""
    if by_type and t not in _BROAD_TYPES:
        return by_type
    # The board's Description often names what a device is ('iPhone or MacBook').
    hay = " ".join([row.get("Device", ""), row.get("Hostname", ""),
                    row.get("Vendor", ""), home_entry(row.get("Device", ""))[1]]).lower()
    for pattern, cat in _CATEGORY_RULES:
        if re.search(pattern, hay):
            return cat
    return by_type or "Other / Unknown"


_GENERIC_HOST = re.compile(
    r"^(mac|imac|iphone|ipad|ipod|android|localhost|espressif|amazon|samsung|"
    r"sony|guest|unknown|wlan0|lwip)\b", re.I)


def suggest_pairs(master):
    """Suggest MACs that are probably the same physical device (e.g. a box with
    both wired and Wi-Fi NICs). Signal: two+ MACs reporting the *same* distinctive
    hostname. Generic/rotating names (Mac, iPhone, ...) are excluded. Returns a
    list of row-groups not already unified under one friendly name."""
    by_host = {}
    for r in master.values():
        h = r["Hostname"].strip()
        if name_quality(h) < 2 or _GENERIC_HOST.match(h):
            continue
        by_host.setdefault(h.lower(), []).append(r)

    out, grouped = [], set()
    for rows in by_host.values():
        macs = {r["MAC"] for r in rows}
        devs = {r["Device"] for r in rows}
        already = len(devs) == 1 and "" not in devs   # all share one real name
        if len(macs) >= 2 and not already:
            out.append(sorted(rows, key=lambda r: ip_key(r["IP"])))
            grouped |= macs

    # A router that sees a name twice suffixes the second ('homeassistant-29').
    # On its own that also describes three HS200 switches (HS200, HS200-47,
    # HS200-80), so it counts only for one OUI on *different* link types: a
    # box on both Ethernet and Wi-Fi.
    by_base = {}
    for host, rows in by_host.items():
        base = re.sub(r"-\d{1,3}$", "", host)
        by_base.setdefault(base, []).extend(r for r in rows if r["MAC"] not in grouped)
    for rows in by_base.values():
        by_oui = {}
        for r in rows:
            by_oui.setdefault(r["MAC"][:8], []).append(r)
        for grp in by_oui.values():
            links = {link_class(r["Link"]) for r in grp} - {""}
            devs = {r["Device"] for r in grp}
            if len(grp) >= 2 and len(links) >= 2 and not (len(devs) == 1 and "" not in devs):
                out.append(sorted(grp, key=lambda r: ip_key(r["IP"])))
    return out


# Vendors that ship many single-radio units, where adjacent MACs are different
# physical devices (not a dual-NIC box) -> excluded from the MAC-sequence guess.
_BULK_VENDORS = re.compile(
    r"espressif|beken|tuya|amazon|sichuan|mega well|ampak|murata|tp-?link|belkin|"
    r"obihai|ecobee|orbit|wyze|roku|immedia|raysharp|seiko|chamberlain|tianjin|"
    r"philips|physical graph|onkyo|solaredge", re.I)


def _mac_suffix(mac):
    return int(mac.replace(":", "")[6:], 16)   # lower 24 bits


def suggest_pairs_by_mac(master):
    """Opt-in, looser heuristic: a device's wired + Wi-Fi NICs often get adjacent
    MACs from the same OUI. Group same-OUI MACs whose suffixes differ by <=3,
    excluding bulk single-radio IoT vendors. Higher recall, lower precision -
    review before applying. Pairs with differing Link types rank as stronger."""
    by_oui = {}
    for r in master.values():
        if len(r["MAC"]) != 17 or _BULK_VENDORS.search(r["Vendor"]):
            continue
        by_oui.setdefault(r["MAC"][:8], []).append(r)

    out = []
    for rows in by_oui.values():
        rows = sorted(rows, key=lambda r: _mac_suffix(r["MAC"]))
        for a, b in zip(rows, rows[1:]):
            if a["Device"] and a["Device"] == b["Device"]:
                continue                       # already grouped
            if 1 <= _mac_suffix(b["MAC"]) - _mac_suffix(a["MAC"]) <= 3:
                out.append([a, b])
    return out


# --------------------------------------------------------------------------- #
# Wi-Fi neighbor-scan classifier (mine vs neighbor)
# --------------------------------------------------------------------------- #
def home_ssids():
    """Home SSID(s) from: NETINV_HOME_SSIDS env, config [netinv] home_ssids
    (both comma-separated), and home_ssids.txt (one per line)."""
    out = set()
    for src in (os.environ.get("NETINV_HOME_SSIDS", ""), _CONFIG.get("home_ssids", "")):
        out |= {s.strip().lower() for s in src.split(",") if s.strip()}
    if os.path.exists(HOME_SSIDS_FILE):
        with open(HOME_SSIDS_FILE) as f:
            out |= {ln.strip().lower() for ln in f if ln.strip()}
    return out


def parse_wifi_scan(text):
    """Parse a pasted/exported Wi-Fi survey. Tolerant: per line it pulls a BSSID,
    the RSSI ('-NN dBm'), the SSID (text between them, may be blank/hidden), and
    carries forward the band ('2.4/5/6 GHz') and channel when present."""
    mac_re = re.compile(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})")
    rssi_re = re.compile(r"(-?\d{1,3})\s*dBm")
    band_re = re.compile(r"\b(2\.4|5|6)\s?GHz\b", re.I)
    band, chan, out = "", "", []
    for line in text.splitlines():
        if not line.strip():
            continue
        bm = band_re.search(line)
        if bm:
            band = bm.group(1) + " GHz"
        mm = mac_re.search(line)
        if not mm:
            continue
        bssid = norm_mac(mm.group(1))
        rm = rssi_re.search(line)
        rssi = int(rm.group(1)) if rm else None
        # leading channel number (token before the MAC, after any band)
        head = line[:mm.start()]
        cm = re.search(r"\b(\d{1,3})\b\s*$", head.replace(band, ""))
        if cm:
            chan = cm.group(1)
        # SSID = text between MAC and RSSI, cleaned of tabs
        mid = line[mm.end():(rm.start() if rm else len(line))]
        ssid = re.sub(r"\s+", " ", mid).strip()
        out.append({"band": band, "chan": chan, "bssid": bssid,
                    "ssid": ssid, "rssi": rssi})
    return out


def radio_match(bssid, inv_macs):
    """Return the inventory MAC that is the same physical device as this BSSID,
    or None. A device's AP/Direct radio differs from its client MAC only in the
    locally-administered bit (same last 5 octets) or by a small last-octet offset
    (same first 5 octets)."""
    b = bssid.upper()
    if b in inv_macs:
        return b
    for m in inv_macs:
        if m[3:] == b[3:]:                       # same last 5 octets (LA-bit flip)
            return m
    try:
        bp, blast = b[:14], int(b[15:], 16)
        for m in inv_macs:
            if m[:14] == bp and abs(int(m[15:], 16) - blast) <= 4:
                return m
    except ValueError:
        pass
    return None


def classify_scan(items, master):
    ssids = home_ssids()
    inv_macs = set(master)
    for it in items:
        match = radio_match(it["bssid"], inv_macs)
        if match:
            dev = master[match]["Device"] or master[match]["Hostname"] or "(unnamed)"
            it["verdict"], it["why"], it["match"] = "MINE", f"device: {dev}", match
        elif it["ssid"] and it["ssid"].lower() in ssids:
            it["verdict"], it["why"], it["match"] = "MINE", f"your SSID '{it['ssid']}'", ""
        else:
            it["verdict"], it["why"], it["match"] = "neighbor", "", ""
    return items


def write_xlsx(master):
    """Multi-tab workbook: Devices (by IP), By Device (grouped), Summary."""
    try:
        import xlsxwriter
    except ImportError:
        logs.problem("xlsx skipped (`pip install xlsxwriter`)")
        return

    rows = sorted(master.values(), key=lambda r: ip_key(r["IP"]))
    # Names and hostnames come from the network (or the gateway): a cell must
    # stay text, never become a live formula ("=...") or a link.
    wb = xlsxwriter.Workbook(REPORT_XLSX, {"strings_to_formulas": False,
                                           "strings_to_urls": False})
    hdr = wb.add_format({"bold": True, "bg_color": "#1F4E78", "font_color": "white",
                         "border": 1})
    cell = wb.add_format({"border": 1})
    title = wb.add_format({"bold": True, "font_size": 14})

    # --- Sheet 1: Devices (full detail, sorted by IP) ---
    ws = wb.add_worksheet("Devices")
    cols = ["IP", "Device", "Category", "Link", "Band", "Signal", "Status", "MAC",
            "Vendor", "Hostname", "FirstSeen", "LastSeen", "Source", "Notes"]
    widths = [14, 28, 20, 10, 10, 16, 9, 19, 26, 24, 19, 12, 14, 24]
    for c, (name, wdt) in enumerate(zip(cols, widths)):
        ws.set_column(c, c, wdt)
        ws.write(0, c, name, hdr)
    for i, r in enumerate(rows, start=1):
        vals = [r["IP"], r["Device"], categorize(r), link_class(r["Link"]),
                band(r["Link"]), rssi_label(rssi_of(r)), r["Status"], r["MAC"],
                r["Vendor"], r["Hostname"],
                r["FirstSeen"], r["LastSeen"], r["Source"], r["Notes"]]
        for c, v in enumerate(vals):
            ws.write(i, c, v, cell)
    ws.freeze_panes(1, 0)
    ws.autofilter(0, 0, len(rows), len(cols) - 1)

    # --- Sheet 2: By Device (grouped; multi-MAC devices on one row) ---
    groups = OrderedDict()
    for r in rows:
        key = r["Device"] or f"(unnamed) {r['MAC']}"
        groups.setdefault(key, []).append(r)
    ws2 = wb.add_worksheet("By Device")
    cols2 = ["Device", "Category", "Status", "Signal", "Connection", "#MACs",
             "IP(s)", "MAC(s)", "Vendor", "LastSeen", "Notes"]
    widths2 = [28, 20, 12, 16, 22, 7, 30, 40, 26, 12, 24]
    for c, (name, wdt) in enumerate(zip(cols2, widths2)):
        ws2.set_column(c, c, wdt)
        ws2.write(0, c, name, hdr)
    grp_sorted = sorted(groups.items(),
                        key=lambda kv: ip_key(min((x["IP"] for x in kv[1] if x["IP"]),
                                                  default="")))
    for i, (name, grp) in enumerate(grp_sorted, start=1):
        disp = "" if name.startswith("(unnamed)") else name
        conns = sorted({band(x["Link"]) for x in grp if band(x["Link"])})
        vals = [disp, categorize(grp[0]),
                "/".join(sorted({x["Status"] for x in grp})),
                rssi_label(group_rssi(grp)),
                " + ".join(conns),
                len(grp),
                ", ".join(sorted({x["IP"] for x in grp if x["IP"]}, key=ip_key)),
                ", ".join(x["MAC"] for x in grp),
                ", ".join(sorted({x["Vendor"] for x in grp if x["Vendor"]})),
                max((x["LastSeen"] for x in grp), default=""),
                " | ".join(sorted({x["Notes"] for x in grp if x["Notes"]}))]
        for c, v in enumerate(vals):
            ws2.write(i, c, v, cell)
    ws2.freeze_panes(1, 0)
    ws2.autofilter(0, 0, len(grp_sorted), len(cols2) - 1)

    # --- Sheet 3: Summary (rollups) ---
    ws3 = wb.add_worksheet("Summary")
    ws3.set_column(0, 0, 22)
    ws3.set_column(1, 3, 12)

    def table(start_row, header, counter):
        ws3.write(start_row, 0, header, title)
        ws3.write(start_row + 1, 0, header.split(" by ")[-1], hdr)
        ws3.write(start_row + 1, 1, "Total", hdr)
        ws3.write(start_row + 1, 2, "Online", hdr)
        r = start_row + 2
        for k in sorted(counter, key=lambda x: -counter[x]["total"]):
            ws3.write(r, 0, k, cell)
            ws3.write(r, 1, counter[k]["total"], cell)
            ws3.write(r, 2, counter[k]["online"], cell)
            r += 1
        return r + 1

    def tally(keyfn):
        out = {}
        for r in rows:
            k = keyfn(r) or "(unknown)"
            out.setdefault(k, {"total": 0, "online": 0})
            out[k]["total"] += 1
            out[k]["online"] += (r["Status"] == "online")
        return out

    nxt = table(0, "Devices by Category", tally(categorize))
    nxt = table(nxt, "Devices by Connection", tally(lambda r: link_class(r["Link"]) or "Unknown"))
    nxt = table(nxt, "Devices by Band", tally(lambda r: band(r["Link"]) or "Unknown"))
    table(nxt, "Devices by Status", tally(lambda r: r["Status"]))

    # --- Sheet 4: Suggested Pairs (likely same physical device) ---
    pairs = suggest_pairs(master)
    if pairs:
        ws4 = wb.add_worksheet("Suggested Pairs")
        cols4 = ["Shared hostname", "Links", "MACs", "IPs", "Current name(s)",
                 "Suggested command"]
        for c, (name, wdt) in enumerate(zip(cols4, [24, 20, 40, 28, 24, 50])):
            ws4.set_column(c, c, wdt)
            ws4.write(0, c, name, hdr)
        for i, grp in enumerate(pairs, start=1):
            host = grp[0]["Hostname"]
            macs = [r["MAC"] for r in grp]
            links = " + ".join(sorted({link_class(r["Link"]) for r in grp if link_class(r["Link"])}))
            names = sorted({r["Device"] for r in grp if r["Device"]})
            suggested = names[0] if names else host
            cmd = f'./netinv.py name "{suggested}" ' + " ".join(macs)
            for c, v in enumerate([host, links, ", ".join(macs),
                                   ", ".join(r["IP"] for r in grp),
                                   ", ".join(names), cmd]):
                ws4.write(i, c, v, cell)
        ws4.freeze_panes(1, 0)

    wb.close()
    logs.note(f"wrote {REPORT_XLSX}")


def write_reports(master):
    """The reports made from the inventory. They can be made again, so one that
    can't be written (a full disk, a file held open) is a warning: it must not
    cost the caller what it does next, like logging who joined."""
    try:
        _write_reports(master)
    except Exception as e:  # noqa: BLE001
        warn(f"reports not written: {type(e).__name__}: {e}")


def _write_reports(master):
    prune_events()   # keep the join history bounded
    master = shown(master)
    # group by device (unnamed -> each MAC is its own group)
    groups = OrderedDict()
    for row in sorted(master.values(),
                      key=lambda r: (r["Device"] == "", r["Device"].lower(), ip_key(r["IP"]))):
        key = row["Device"] or f"(unnamed) {row['MAC']}"
        groups.setdefault(key, []).append(row)

    # by-device CSV
    with open(REPORT_BY_DEVICE, "w", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["Device", "Status", "Signal", "IPs", "MACs", "Vendors",
                    "Hostnames", "LastSeen", "Notes"])
        for name, rows in groups.items():
            disp = name if not name.startswith("(unnamed)") else ""
            w.writerow([
                disp,
                "/".join(sorted({r["Status"] for r in rows})),
                rssi_label(group_rssi(rows)),
                ", ".join(sorted({r["IP"] for r in rows if r["IP"]}, key=ip_key)),
                ", ".join(r["MAC"] for r in rows),
                ", ".join(sorted({r["Vendor"] for r in rows if r["Vendor"]})),
                ", ".join(sorted({r["Hostname"] for r in rows if r["Hostname"]})),
                max((r["LastSeen"] for r in rows), default=""),
                " | ".join(sorted({r["Notes"] for r in rows if r["Notes"]})),
            ])

    # markdown
    named = [(n, r) for n, r in groups.items() if not n.startswith("(unnamed)")]
    unnamed = [(n, r) for n, r in groups.items() if n.startswith("(unnamed)")]
    total = len(master)
    online = sum(1 for r in master.values() if r["Status"] == "online")
    with open(REPORT_MD, "w") as f:
        f.write(f"# Network inventory — {dt.date.today().isoformat()}\n\n")
        f.write(f"- Total MACs tracked: **{total}**  ·  online now: **{online}**  ·  "
                f"named devices: **{len(named)}**  ·  unnamed MACs: **{len(unnamed)}**\n\n")
        f.write("## Named devices\n\n")
        f.write("| Device | Status | Signal | IP(s) | MAC(s) | Vendor | Last seen | Notes |\n")
        f.write("|---|---|---|---|---|---|---|---|\n")
        for name, rows in named:
            f.write("| {} | {} | {} | {} | {} | {} | {} | {} |\n".format(
                name,
                "/".join(sorted({r["Status"] for r in rows})),
                rssi_label(group_rssi(rows)) or "—",
                "<br>".join(sorted({r["IP"] for r in rows if r["IP"]}, key=ip_key)),
                "<br>".join(r["MAC"] for r in rows),
                "<br>".join(sorted({r["Vendor"] for r in rows if r["Vendor"]})),
                max((r["LastSeen"] for r in rows), default=""),
                " ".join(sorted({r["Notes"] for r in rows if r["Notes"]})),
            ))
        f.write(f"\n## Unnamed MACs ({len(unnamed)}) — assign a friendly name\n\n")
        f.write("Use: `./netinv.py name \"Friendly Name\" <mac> [<mac> ...]`\n\n")
        f.write("| Status | Signal | IP | MAC | Vendor | Hostname |\n|---|---|---|---|---|---|\n")
        for _, rows in unnamed:
            r = rows[0]
            f.write(f"| {r['Status']} | {rssi_label(rssi_of(r)) or '—'} | {r['IP']} "
                    f"| {r['MAC']} | {r['Vendor']} | {r['Hostname']} |\n")
    logs.note(f"wrote {REPORT_MD}\n  wrote {REPORT_BY_DEVICE}")
    write_xlsx(master)


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #
def keychain_creds():
    """Read the router login from the macOS Keychain (Passwords app /
    `security`). The entry is an internet-password whose 'server' is the router
    host; its account is the username and its secret is the password.

    Store it once with:  ./netinv.py set-router-password
    or manually:
      security add-internet-password -s 192.168.1.1 -a admin -w 'PASS' -U
    """
    try:
        pw = subprocess.run(
            ["security", "find-internet-password", "-s", ROUTER_HOST, "-w"],
            capture_output=True, text=True, timeout=15)
        if pw.returncode != 0:
            return None, None
        password = pw.stdout.strip()
        # account (username) lives in the attribute dump
        attrs = subprocess.run(
            ["security", "find-internet-password", "-s", ROUTER_HOST],
            capture_output=True, text=True, timeout=15).stdout
        m = re.search(r'"acct"<blob>="([^"]*)"', attrs)
        user = (m.group(1) if m else "") or "admin"
        return user, password
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None, None


def get_router_creds():
    # 1) explicit env wins (useful for headless/cron)
    user = os.environ.get("NETINV_ROUTER_USER")
    pw = os.environ.get("NETINV_ROUTER_PASS")
    if user and pw:
        return user, pw
    # 2) macOS Keychain, or this copy's credential store (the Sources page)
    ku, kpw = gateway_creds()
    if kpw:
        print(f"  using stored router credentials (account '{ku}')")
        return ku, kpw
    # 3) interactive fallback
    import getpass
    print(f"  no Keychain entry for {ROUTER_HOST}; prompting "
          f"(store it with: ./netinv.py set-router-password)")
    user = user or input("Router username [admin]: ").strip() or "admin"
    pw = pw or getpass.getpass("Router password: ")
    return user, pw


CARRIED_NOTE = "name carried from"


def carry_names(master):
    """A phone that joins on a new private Wi-Fi address keeps its name: an
    unnamed private (randomized) MAC whose distinctive network name belongs
    to exactly one named device, all of whose MACs with that name are private
    too, takes that device's name. (Real-MAC look-alikes, such as an Apple TV
    and a plug both called 'Living Room', are left to the Devices page.)
    A network name is whatever a device chooses to send, so this is only a
    guess: it happens only while every old address is offline (a phone has
    one address at a time), the row's Notes say the name was carried and
    needs confirming, and the new-device alert says it's a new address
    claiming that name. Returns [(mac, name)]; run before auto_name, which
    would otherwise name it after its network name."""
    owners = {}
    for r in master.values():
        h = r["Hostname"].strip()
        if not h or name_quality(h) < 2 or _GENERIC_HOST.match(h):
            continue
        owners.setdefault(h.lower(), []).append(r)
    moved = []
    for r in master.values():
        if r["Device"] or not is_local_admin_mac(r["MAC"]):
            continue
        rows = [o for o in owners.get(r["Hostname"].strip().lower(), []) if o is not r]
        names = {o["Device"] for o in rows}
        if len(names) != 1 or "" in names:
            continue
        if not all(is_local_admin_mac(o["MAC"]) for o in rows):
            continue
        if any(o["Status"] == "online" for o in rows):
            continue        # the old address is still here: two devices, not one
        r["Device"] = rows[0]["Device"]
        r["Notes"] = (f"{CARRIED_NOTE} {rows[0]['MAC']} (same network name); confirm "
                      + (r["Notes"] or "")).strip()
        moved.append((r["MAC"], r["Device"]))
        log(f"named new private address {r['MAC']} '{r['Device']}' (same network "
            f"name '{r['Hostname']}' as its old address)")
    return moved


def auto_name(master):
    """Fill blank Device names from a high-quality discovered Hostname. Never
    overwrites a name you've set. Returns the number of devices auto-named.
    A name already taken gets a number ('Amazon Echo Dot 2'): one Device name
    is one physical device, so three Dots must not merge into one."""
    import home
    taken = {home.name_key(r["Device"]) for r in master.values() if r["Device"]}
    n = 0
    for row in master.values():
        if row["Device"]:
            continue
        if name_quality(row["Hostname"]) >= 3:
            name, i = row["Hostname"], 1
            while home.name_key(name) in taken:
                i += 1
                name = f"{row['Hostname']} {i}"
            row["Device"] = name
            taken.add(home.name_key(name))
            n += 1
    return n


def cmd_update(args):
    master = load_master()
    base = user_snapshot(master)         # to keep renames made while we scan
    before = set(master)                 # MACs known before this run
    sightings = []
    do_local = args.scan or not (args.router or args.import_csv is not None)
    if args.import_csv is not None:
        sightings += import_csv(args.import_csv or DEFAULT_IMPORT)
    if args.router and src_here("gateway"):
        u, p = get_router_creds()
        sightings += router_scan(u, p)
    if do_local:
        sightings += local_scan(do_sweep=not args.no_sweep)
        if not args.no_ssdp and src_on("ssdp"):
            sightings += ssdp_discover()
        if not args.no_mdns and src_on("mdns"):
            sightings += mdns_discover()

    before_status = {m: r["Status"] for m, r in master.items()}
    seen = merge(master, sightings)
    if merge.partial:
        print(f"  ! this scan saw only {len(seen)} of the devices online before it: "
              "marking nobody as gone (run with a full sweep to check them)")
    filled = enrich_vendors(master)
    if filled:
        print(f"  filled {filled} vendor(s) via OUI lookup")
    if args.cloud:
        import connectors
        cloud_merge(master, connectors.discover(report=source_ok))
    carry_names(master)
    if args.auto_name:
        named = auto_name(master)
        print(f"  auto-named {named} device(s) from discovery")
    if args.fingerprint:
        # new joins first, then still-unnamed online devices not yet fingerprinted
        new = [master[m] for m in master if m not in before]
        todo = new + [r for r in master.values()
                      if not r["Device"] and r["Status"] == "online" and r["IP"]
                      and "fp:" not in r["Notes"] and r not in new]
        todo = todo[:args.fp_limit]
        if todo:
            print(f"  fingerprinting {len(todo)} device(s) (active nmap)...")
            fingerprint_rows(todo, fast=args.fp_fast, apply_notes=True, verbose=False)
    save_master(master, base)
    # an imported export isn't a real "join", so only flag new devices when we
    # actually looked at the live network this run
    if do_local or args.router:
        report_new(master, before, do_notify=args.notify)
        report_presence(master, before_status)
    write_reports(master)
    print(f"\n  {len(master)} MACs in {MASTER}  ·  {len(seen)} online this run")
    unnamed = sum(1 for r in master.values() if not r["Device"])
    if unnamed:
        print(f"  {unnamed} MACs have no friendly name yet — see {REPORT_MD}")
    pairs = suggest_pairs(master)
    if pairs:
        print(f"  {len(pairs)} possible wired+wifi device(s) detected — "
              f"run ./netinv.py pairs")


def cmd_watch(args):
    """Poll the network on an interval and alert when a new device joins."""
    logs.service()
    import time
    use_router = not args.no_router
    print(f"  watching {SUBNET} every {args.interval}s "
          f"(router={'on' if use_router else 'off'}, notify={'on' if args.notify else 'off'})"
          f" — Ctrl-C to stop")
    import monitor
    gateway_every = 0 if use_router else (monitor.parse_duration(GATEWAY_EVERY) or 0)
    creds = get_router_creds() if (use_router or gateway_every) else (None, None)
    last_gateway = 0.0
    import monitor
    sync_every = monitor.parse_duration(SYNC_EVERY) or 900
    last_sync = 0.0
    traffic_every = (monitor.parse_duration(TRAFFIC_EVERY) or 0) if TRAFFIC_VIA else 0
    last_traffic = 0.0
    listener = None
    if TRAFFIC_VIA and LISTEN and not args.once:
        listener = JoinListener(TRAFFIC_VIA, SYNC_KEY)
        print(f"  listening for DHCP/ARP joins on {TRAFFIC_VIA}")
    n = 0
    partial_streak = 0
    present = None                       # who was home last poll (PEOPLE_NOTIFY)
    clocks = {}                          # when each housekeeping check last ran
    gateway_applied = [""]               # the last client list from the Pi applied
    running_version()                    # the code this process started with
    while True:
        n += 1
        if listener:
            listener.ensure()
        master = load_master()
        base = user_snapshot(master)
        if gateway_every and creds[1] and time.time() - last_gateway >= gateway_every \
                and src_here("gateway"):
            last_gateway = time.time()
            log(f"gateway: refreshed signal for {gateway_refresh(master, creds)} device(s)")
        elif not src_here("gateway"):     # read on the Pi: apply each new client list
            got = remote_gateway_pass(master, gateway_applied)
            if got:
                log(f"gateway (from {node_label(sources_mod.runner('gateway'))}): "
                    f"refreshed signal for {got} device(s)")
        before = set(master)
        before_status = {m: r["Status"] for m, r in master.items()}
        before_detail = detail_snapshot(master)
        before_seen = {m: r["LastSeen"] for m, r in master.items()}
        sightings, scan_began = [], time.monotonic()
        if use_router and creds[1] and src_here("gateway"):
            sightings += router_scan(*creds)
        # Only hosts answering now count, so leave/back times are this poll's,
        # not whenever the ARP cache lets go (~20 min later).
        sightings += verify_live(local_scan(do_sweep=not args.no_sweep))
        if not args.no_ssdp and src_on("ssdp"):
            sightings += ssdp_discover()
        if not args.no_mdns and src_on("mdns"):
            sightings += mdns_discover()
        if listener:
            sightings += listener.drain()
        # Nobody at all answered (Wi-Fi down, the Mac away from home, the
        # sweep tools failing): that says nothing about the devices. Leave
        # every status as it is instead of marking the house offline, logging
        # a 'leave' per device and alerting on each monitor half an hour on.
        blind = poll_is_blind(sightings)
        heard = Counter(s["source"] for s in sightings)
        took = (f"scan {time.monotonic() - scan_began:.0f} s: "
                + ", ".join(f"{k} {v}" for k, v in heard.items()))
        source_ok("scan", not blind, count=len({s["mac"] for s in sightings}) or None,
                  message=f"the scan heard nothing on {SUBNET}" if blind else "")
        if blind:
            warn(f"poll #{n}: the scan heard nothing on {SUBNET}; presence left unchanged")
            seen = set()
        else:
            # A drop that lasts PARTIAL_POLLS polls is real: accept it.
            seen = merge(master, sightings, guard=partial_streak + 1 < PARTIAL_POLLS)
            partial = merge.partial
            if partial:
                partial_streak += 1
                warn(f"poll #{n}: saw only {len(seen)} devices, far fewer than were online; "
                     f"marking nobody as gone ({partial_streak}/{PARTIAL_POLLS})")
            elif is_partial(sum(1 for v in before_status.values() if v == "online"), len(seen)):
                warn(f"poll #{n}: still few devices after {PARTIAL_POLLS} polls; accepting it")
                partial_streak = 0
            else:
                partial_streak = 0
            carry_names(master)
            auto_name(master)
            save_master(master, base)
            new = report_new(master, before, do_notify=args.notify)
            left, back = report_presence(master, before_status)
            changes = report_changes(master, before_detail)
            log(f"poll #{n}: {len(seen)} online, {len(new)} new, "
                f"{len(changes)} changed, {len(left)} left, {len(back)} back ({took})")
            if args.email:
                email_events(master, new, changes, long_absent(back, before_seen))
            write_reports(master)
        force = refresh_requests_pass(master)
        if not args.no_monitor:
            monitor_pass(master, seen, do_email=args.email, do_notify=args.notify,
                         lan_checked=not (blind or merge.partial),
                         cloud="now" if force else "auto")
        housekeeping(clocks, blind=blind, do_email=args.email, do_notify=args.notify,
                     once=args.once)
        health_alerts(do_email=args.email, do_notify=args.notify)
        if n % 30 == 1:                      # about hourly: forecasts move slowly
            try:
                forecast_alerts(do_email=args.email, do_notify=args.notify)
                battery_reminders(do_email=args.email, do_notify=args.notify)
            except (OSError, ValueError) as e:
                warn(f"battery forecast: {e}")
        if PEOPLE_NOTIFY and not blind and not merge.partial:
            now_present = api_people(shown(master))
            for who, what, since in people_changes(present or [], now_present):
                log(f"{who} {what}")
                if args.notify:
                    notify(f"{who} {what}", f"at {(since or '')[11:16]}")
                if args.email:
                    send_email(f"netinventory: {who} {what}", f"{who} {what} at {since}.")
            present = now_present
        if traffic_every and not args.once and time.time() - last_traffic >= traffic_every \
                and src_here("traffic"):
            last_traffic = time.time()
            threading.Thread(target=traffic_refresh, daemon=True).start()
        sync_target = args.sync or SYNC_TARGET
        # mail queued for the website goes on its way within the minute
        if sync_target and (time.time() - last_sync >= sync_every
                            or (_MAIL_QUEUED[0] and time.time() - last_sync >= 60)):
            mail, _MAIL_QUEUED[0] = _MAIL_QUEUED[0], False
            if args.once:                # the process ends here: see it through
                run_sync(sync_target)
            elif start_sync(sync_target):
                last_sync = time.time()
            else:                        # still at the last one: ask again next poll
                _MAIL_QUEUED[0] = mail or _MAIL_QUEUED[0]
        if not blind:                    # a blind watch shouldn't look healthy outside
            heartbeat()
        if args.once:
            break
        time.sleep(args.interval)


# --------------------------------------------------------------------------- #
# device monitors: offline too long, battery low  (rules in monitor.py)
# --------------------------------------------------------------------------- #
MONITOR_WORD = {"offline": "OFFLINE", "online": "BACK ONLINE",
                "battery-low": "BATTERY LOW", "battery-ok": "BATTERY OK"}


_VERSION = [None]


def running_version():
    """The commit this process started with (status.code_version)."""
    if _VERSION[0] is None:
        import status
        _VERSION[0] = status.code_version(HERE)
    return _VERSION[0]


# What a backup holds: every synced file, plus a few only this copy has.
BACKUP_EXTRA = ("home_ssids.txt", "cloud_devices.csv", "audit.csv", "internet.json",
                "ha_presence.json")


def backup_files():
    import sync
    return [*sync.FILES, *BACKUP_EXTRA]


def backup_pass(record=True):
    """Today's backup (status.make_backup); returns its path or None."""
    import status
    try:
        path, names = status.make_backup(DATA_DIR, BACKUP_DIR, backup_files(),
                                         keep_days=BACKUP_KEEP_DAYS)
    except OSError as e:
        warn(f"backup: {e}")
        if record:
            source_ok("backup", False, message=str(e))
        return None
    kept = status.list_backups(BACKUP_DIR)
    if path:
        log(f"backup: {os.path.basename(path)} ({len(names)} files, "
            f"{os.path.getsize(path) // 1024} KB); {len(kept)} kept")
    if record:
        source_ok("backup", bool(path), count=len(kept),
                  message=(f"{len(names)} files, newest {kept[0]['date']}, "
                           f"{len(kept)} kept (up to {BACKUP_KEEP_DAYS} days)") if path
                  else "nothing to back up")
    return path


def internet_pass(do_email=False, do_notify=False):
    """Is the internet up? Records it (internet.json) and tells about an
    outage of INTERNET_ALERT_MIN minutes once it's over (an email can't
    leave while it's down)."""
    import status
    up = status.check_internet()
    change = status.record_internet(INTERNET_JSON, up)
    source_ok("internet", up, message="" if up else
              "no answer from 1.1.1.1, 8.8.8.8 or 9.9.9.9")
    if change and change[0] == "down":
        warn("the internet is down (the home network still answers)")
    elif change:
        tell_outage(*change, do_email=do_email, do_notify=do_notify)
        _outage_told(change[1])
    return up


def tell_outage(start, end, *, do_email=False, do_notify=False, where=""):
    """Log an outage that ended, and email / notify about one of
    INTERNET_ALERT_MIN minutes or more (an email can't leave while it's down)."""
    a, b = (dt.datetime.fromisoformat(t) for t in (start, end))
    mins = round((b - a).total_seconds() / 60)
    msg = f"The internet was down from {a:%H:%M} to {b:%H:%M} ({mins} min){where}."
    log(msg)
    if mins >= INTERNET_ALERT_MIN:
        if do_notify:
            notify("Internet outage", msg)
        if do_email:
            ok, why = send_email(f"netinventory: internet was down {mins} min", msg)
            if not ok:
                warn(f"internet outage email: {why}")


INTERNET_TOLD = os.path.join(DATA_DIR, ".internet_told")   # this copy's, never synced


def _outage_told(end=None):
    """The end of the last outage this copy has told about; with `end`, set it."""
    if end:
        store.write_text(INTERNET_TOLD, end)
        return end
    try:
        with open(INTERNET_TOLD) as f:
            return f.read().strip()
    except OSError:
        return None


def remote_outages_pass(do_email=False, do_notify=False):
    """The scanner, when the internet check runs on another copy (the Pi):
    tell about each outage it recorded (internet.json syncs here), once.
    The first time, only outages from now on."""
    import status
    outs = [o for o in status.load_json(INTERNET_JSON).get("outages", [])
            if isinstance(o, list) and len(o) == 2 and o[1]]
    told = _outage_told()
    if told is None:
        _outage_told(max([o[1] for o in outs], default=now_stamp().replace(" ", "T")))
        return 0
    new = sorted((o for o in outs if o[1] > told), key=lambda o: o[1])
    for a, b in new:
        tell_outage(a, b, do_email=do_email, do_notify=do_notify,
                    where=f", seen by {node_label(check_node('internet'))}")
    if new:
        _outage_told(new[-1][1])
    return len(new)


def speed_pass():
    import status
    mbps = status.measure_speed(SPEED_URL)
    if mbps is None:
        warn("speed test: the download failed")
        return None
    status.record_speed(INTERNET_JSON, mbps)
    log(f"speed test: {mbps} Mbit/s down")
    return mbps


def code_pass():
    """Is this the latest code? (status.code_check, fetches origin)."""
    import status
    ok, msg = status.code_check(HERE, running_version())
    source_ok("code", ok, message=msg)
    return ok, msg


def housekeeping(clocks, *, blind=False, do_email=False, do_notify=False, once=False):
    """The scanner's own checks, each on its own clock (clocks: name ->
    when it last ran). Slow ones run in the background. A source assigned
    to another copy (the Sources page's Runs on) runs there instead."""
    import monitor
    now = time.time()

    def due(name, every):
        if every and now - clocks.get(name, 0) >= every:
            clocks[name] = now
            return True
        return False
    internet = src_here("internet")
    if INTERNET_CHECK and not blind and internet:
        internet_pass(do_email, do_notify)
    elif not internet and src_on("internet") and not alerts_elsewhere("internet"):
        remote_outages_pass(do_email, do_notify)   # the Pi checks but can't email
    if not once and not blind and internet \
            and due("speed", monitor.parse_duration(SPEED_EVERY) or 0):
        threading.Thread(target=speed_pass, daemon=True).start()
    if CODE_CHECK and not once and due("code", 3600):
        threading.Thread(target=code_pass, daemon=True).start()
    today = dt.date.today().isoformat()
    if clocks.get("backup") != today:
        clocks["backup"] = today
        backup_pass()
    if not once and not blind and clocks.get("backfill") != today:
        clocks["backfill"] = today           # daily: HA keeps 10 days, so nothing is lost
        import connectors
        if connectors.creds("ha") is not None:
            try:
                battery_backfill(log_fn=log)
            except Exception as e:  # noqa: BLE001  (HA down: tomorrow's run covers it)
                warn(f"battery backfill: {e}")
    if due("ha", monitor.parse_duration(HA_PRESENCE_EVERY) or 0) and src_here("ha-presence"):
        ha_presence_pass()
    if not blind and due("ha-rooms", monitor.parse_duration(HA_ROOMS_EVERY) or 0) \
            and src_here("ha-rooms"):
        ha_rooms_pass()
    outbox_pass()                        # mail waiting for this copy to send
    if not once:
        push_requests_pass()             # previews and pushes asked of this copy
    if not once:
        email_change_pass()
    if not once and due("node", 600):
        write_node_info()


def node_pass(clocks, on_change=None):
    """One round on a copy that doesn't scan (the Pi's `netinv sources-run`,
    the website's serve): run what was asked for it, and the sources assigned
    to it when due. What they find goes to source_results.json, their health
    to source_health.json; both sync to the scanner, which merges the names
    and feeds the monitors. on_change() after anything was written."""
    import monitor
    import sources
    now = time.time()

    def due(name, every):
        if every and now - clocks.get(name, 0) >= every:
            clocks[name] = now
            return True
        return False
    wrote = False
    if NODE == "hub" and due("relay", 50):
        try:
            if relay_take():
                wrote = True
        except Exception as e:  # noqa: BLE001
            warn(f"accounts from the website: {e}")
    if due("node", 600):
        write_node_info()
        wrote = True
    if refresh_requests_pass() is not None:
        wrote = True
    if outbox_pass():
        wrote = True
    if push_requests_pass():
        wrote = True
    if can_send_email() and due("alerts", 300):
        health_alerts(do_email=True)    # for the sources this copy runs
    cloud_every = monitor.parse_duration(MONITOR_CLOUD_EVERY) or 3600
    for src in source_catalog():
        if src in sources.FIXED or src == "email" or not src_here(src):
            continue                     # email: outbox_pass above
        try:
            if web_refuses(src):
                if due("refused:" + src, 3600):
                    wrote = True
            elif src == "internet":
                if INTERNET_CHECK:
                    internet_pass(do_email=can_send_email())
                    wrote = True
                if due("speed", monitor.parse_duration(SPEED_EVERY) or 0):
                    threading.Thread(target=speed_pass, daemon=True).start()
            elif src == "ha-presence":
                if due("ha", monitor.parse_duration(HA_PRESENCE_EVERY) or 0):
                    ha_presence_pass()
                    wrote = True
            elif src == "ha-rooms":
                if due("ha-rooms", monitor.parse_duration(HA_ROOMS_EVERY) or 0):
                    ha_rooms_pass()
                    wrote = True
            elif src == "traffic":
                if due("traffic", monitor.parse_duration(TRAFFIC_EVERY) or 0) \
                        and traffic_can_run() and not traffic_running():
                    threading.Thread(target=traffic_refresh, daemon=True).start()
            elif src == "gateway":
                if due("gateway", monitor.parse_duration(GATEWAY_EVERY) or 1800):
                    collect_source(src)
                    wrote = True
            elif due("src:" + src, cloud_every):
                collect_source(src)
                wrote = True
        except Exception as e:  # noqa: BLE001  (one source never stops the others)
            warn(f"{src}: {e}")
            source_ok(src, False, message=str(e)[:300])
            wrote = True
    if wrote and on_change:
        on_change()


def cmd_sources_run(args):
    """Run the sources assigned to this copy (the Pi: netinventory-sources
    service). The scanner runs its own from watch; the website from serve."""
    logs.service()
    if NODE == "scanner" and not args.force:
        sys.exit("  this copy is the scanner: watch runs its sources (--force to run anyway)")
    clocks = {}
    log(f"running the sources assigned to {node_label(NODE)} ({NODE})")
    while True:
        try:
            node_pass(clocks)
        except Exception as e:  # noqa: BLE001
            warn(f"sources: {e}")
        if args.once:
            return
        time.sleep(60)


def collect_source(src):
    """Read src on this copy and record how it went. On a copy that doesn't
    scan, what it found (battery readings, device names, the gateway's
    client list) is kept for the scanner in source_results.json."""
    import connectors
    import sources
    data = {}
    if web_refuses(src):
        return {}
    if src == "gateway":
        user, pw = gateway_creds()
        if not pw:
            source_ok("gateway", False, message=f"no gateway password on {node_label(NODE)}")
            return {}
        data["rows"] = router_scan(user, pw)
    elif src == "ble":
        got = connectors.battery_ble(keep=ble_watched())
        source_ok("ble", got is not None, count=sum(1 for r in got if r["name"]) if got is not None else None,
                  message="" if got is not None else "Bluetooth scan unavailable here")
        data["readings"] = got or []
    elif src == "kasa":
        data["items"] = connectors.discover(["kasa"], report=source_ok)
    elif connectors.creds(src) is None:
        source_ok(src, False, message=f"not set up on {node_label(NODE)}: "
                                      "set up its account on the Sources page")
        return {}
    else:
        if src in connectors.BATTERY_READERS:
            data["readings"] = connectors.batteries([src], ble=False, report=source_ok)
        if src in connectors.DISCOVERERS:
            data["items"] = connectors.discover([src], report=source_ok)
    if NODE != "scanner" and data:
        try:
            sources.put_result(src, json.loads(json.dumps(data, default=str)))
        except (TypeError, ValueError) as e:
            warn(f"{src}: results not kept: {e}")
    return data


def web_refuses(src):
    """On the website: whether src must not run here, recorded as why. Never
    more than this copy can run, and never toward a private address."""
    import connectors
    import sources
    if NODE != "web" or src in SCANNER_CHECKS:
        return False
    ok, why = sources.can_run(src, dict(node_info(), node=NODE))
    url = (connectors.creds(src) or {}).get("url") if ok else None
    try:
        if ok and url:
            check_public_url(url)
    except ValueError as e:
        ok, why = False, str(e)
    if not ok:
        source_ok(src, False, message=f"the website can't run it: {why}")
    return not ok


def relay_take():
    """The Pi: collect the accounts editors typed on the website for the
    sources it runs (POST /api/agent/creds over the agent's HTTPS link and
    token), store each here, and try it. The website held them in memory
    only and forgets them once collected. Returns how many were applied."""
    import sync
    url = sync.check_agent_url(AGENT_URL)
    token = agent_token()
    if not token:
        return 0
    req = urllib.request.Request(url + "/api/agent/creds", data=b'{"op":"take"}', headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json",
        "User-Agent": "netinv-agent"})
    with sync.agent_opener().open(req, timeout=30) as r:
        items = (json.loads(r.read() or b"{}") or {}).get("items") or []
    n = 0
    for it in items:
        src = str(it.get("source") or "")
        if src not in source_catalog():
            continue
        try:
            if it.get("op") == "delete":
                delete_source(src)
                log(f"{src}: account deleted (asked on the website by {it.get('by') or '?'})")
            else:
                fields = it.get("fields") or {}
                if isinstance(fields, dict) and fields.get("url"):
                    check_relayed_url(src, str(fields["url"]))
                if isinstance(fields, dict) and fields.get("smtp_host"):
                    import connectors
                    connectors._public_addresses(str(fields["smtp_host"]),
                                                 int(fields.get("smtp_port") or 587))
                saved = set_credentials(src, fields)
                log(f"{src}: stored {', '.join(saved)} from the website ({it.get('by') or '?'})")
                if refreshable(src):
                    refresh_source(src)
            n += 1
        except ValueError as e:
            source_ok(src, False, message=f"the account typed on the website wasn't stored: {e}")
    if n:
        write_node_info()
    return n


HA_PORT = 8123


def check_relayed_url(src, url):
    """An account URL that came through the website, checked on the Pi
    before it's stored (and so before the Pi fetches it from inside the
    home network). The URL already stored is always fine. Home Assistant:
    on the home network, on its usual port (or the stored one). Anything
    else: a public https address. Raises ValueError."""
    import ipaddress
    import connectors
    from urllib.parse import urlparse
    old = connectors.kc_get(src, "url") or ""
    if old and url.rstrip("/") == old.rstrip("/"):
        return url
    if src != "ha":
        return connectors.check_public_url(url)
    u, o = urlparse(url), urlparse(old)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("Home Assistant's URL must be http:// or https://")
    port = u.port or (443 if u.scheme == "https" else 80)
    if port not in {HA_PORT, o.port or 0} - {0}:
        raise ValueError(f"Home Assistant from the website: port {HA_PORT}"
                         + (f" or {o.port}" if o.port and o.port != HA_PORT else ""))
    try:
        addrs = {i[4][0] for i in socket.getaddrinfo(u.hostname, port, proto=socket.IPPROTO_TCP)}
    except (OSError, UnicodeError) as e:
        raise ValueError(f"{u.hostname} doesn't resolve: {e}") from e
    net = ipaddress.ip_network(SUBNET, strict=False)
    if not addrs or any(ipaddress.ip_address(a.split("%")[0]) not in net for a in addrs):
        raise ValueError("Home Assistant must be on the home network")
    return url


def relay_check(src, values, have):
    """The website's check of an account it passes on to the Pi: known
    fields, one line each; and, since it can't compare with what the Pi
    holds, a changed URL or account always comes with the secrets (have:
    the fields the Pi says it stores). The Pi checks again when it stores it.
    Returns the cleaned {field: value}. Raises ValueError."""
    fields = credential_fields(src)
    if not fields:
        raise ValueError(f"{src} needs no account")
    if not isinstance(values, dict):
        raise ValueError("fields must be an object")
    names = [f for f, _s, _p in fields]
    unknown = set(values) - set(names)
    if unknown:
        raise ValueError("unknown field(s): " + ", ".join(sorted(map(str, unknown))))
    vals = {}
    for k, v in values.items():
        v = str(v if v is not None else "").strip()
        if v:
            if len(v) > 4096 or any(ord(c) < 32 for c in v):
                raise ValueError(f"{k}: one line of at most 4096 characters")
            vals[k] = v
    if not vals:
        raise ValueError("nothing to store")
    missing = [f for f in names if f not in vals and f not in have]
    if missing:
        raise ValueError("still needed: " + ", ".join(missing))
    if any(not s and f in vals for f, s, _p in fields):
        retype = [f for f, s, _p in fields if s and f not in vals]
        if retype and set(have) & {f for f, s, _p in fields if not s}:
            raise ValueError(f"changing an address or account needs {', '.join(retype)} "
                             "typed again")
    return vals


def remote_gateway_pass(master, applied):
    """On the scanner, when the gateway runs on another copy: apply each new
    client list it read (signal, link, names). applied: [the last one's time]."""
    import sources
    d = sources._load_json(SOURCE_RESULTS)
    e = d.get("gateway") if isinstance(d.get("gateway"), dict) else None
    if not e or e.get("at") == applied[0] or "gateway" not in sources.remote_results("rows"):
        return 0
    applied[0] = e.get("at")
    rows = [r for r in e.get("rows") or [] if isinstance(r, dict) and r.get("mac")]
    return apply_gateway_rows(master, rows)


# Sources Check now can read on demand. The LAN scan, mDNS and SSDP run every
# poll anyway.
def refreshable(src):
    import connectors
    return src in ("gateway", "sync", "code", "internet", "backup", "ha-presence", "ha-rooms",
                   "ble",
                   "traffic", "kasa", "email") \
        or src in connectors.BATTERY_READERS or src in connectors.DISCOVERERS


# Checks that only the scanner makes, wherever the Sources page says.
SCANNER_CHECKS = ("sync", "code", "backup")


def check_node(src):
    """The copy that answers Check now for src."""
    import sources
    if src == "email":
        node = mail_route()[1]
        return node or NODE              # each sends its own: the copy asked
    import health
    src = health.parent(src)             # ha/<integration>: the ha-presence pass reads it
    return "scanner" if src in SCANNER_CHECKS else sources.runner(src, path=SOURCES_CSV)


def refresh_source(src, master=None):
    """Check one source now, on this copy, and record how it went
    (source_health.json). Returns its health entry ({} if it records nothing)."""
    import connectors
    import health
    if not refreshable(src):
        raise ValueError(f"{src} can't be checked on demand")
    if src == "email":
        email_check()
    elif web_refuses(src):
        pass
    elif src == "traffic":
        if not traffic_can_run():
            source_ok("traffic", False, message=f"{node_label(NODE)} can't capture: "
                                                "set traffic_via in its config")
        elif not traffic_running():
            threading.Thread(target=traffic_refresh, daemon=True).start()
    elif src == "sync":
        if SYNC_TARGET:                  # only the watch has other work meanwhile
            start_sync(SYNC_TARGET) if logs.in_service() else run_sync(SYNC_TARGET)
        else:
            source_ok("sync", False, message="no sync_target in this copy's config")
    elif src == "code":
        code_pass()
    elif src == "internet":
        internet_pass()
    elif src == "backup":
        backup_pass()
    elif src == "ha-presence":
        if ha_presence_pass() is None and connectors.creds("ha") is None:
            source_ok("ha-presence", False,
                      message=f"Home Assistant isn't set up on {node_label(NODE)}")
    elif src == "ha-rooms":
        if ha_rooms_pass() is None and connectors.creds("ha") is None:
            source_ok("ha-rooms", False,
                      message=f"Home Assistant isn't set up on {node_label(NODE)}")
    elif NODE != "scanner":
        collect_source(src)            # on the website: checked there (check_public_url)
    elif src == "gateway":
        creds = gateway_creds()
        if not creds[1]:
            source_ok("gateway", False, message="no gateway password stored on this copy")
        else:
            master = master if master is not None else load_master()
            base = user_snapshot(master)
            gateway_refresh(master, creds)
            save_master(master, base)
    elif src == "ble":
        got = connectors.battery_ble(keep=ble_watched())
        source_ok("ble", got is not None, count=sum(1 for r in got if r["name"]) if got is not None else None,
                  message="" if got is not None else "Bluetooth scan unavailable")
    elif src == "kasa":
        connectors.discover(["kasa"], report=source_ok)
    elif connectors.creds(src) is None:
        source_ok(src, False, message=f"not set up on this copy: netinv set-cloud {src}")
    elif src in connectors.BATTERY_READERS:
        connectors.batteries([src], ble=False, report=source_ok)
    else:
        connectors.discover([src], report=source_ok)
    return health.load(SOURCE_HEALTH).get(src, {})


# --------------------------------------------------------------------------- #
# The Sources page: turn sources off, pause them, pick the copy that runs
# each (sources.csv, synced), and set up or delete their accounts on the copy
# that runs them (never synced)
# --------------------------------------------------------------------------- #
GATEWAY_FIELDS = [("user", False, "Gateway admin user (usually admin)"),
                  ("password", True, "Gateway admin password")]
# The sources that need no account, in the page's order.
BUILTIN_ORDER = ("gateway", "mdns", "ssdp", "ble", "internet", "ha-presence", "ha-rooms",
                 "kasa", "traffic")
# Login tokens a provider caches next to its credentials (copied with them).
# Login tokens a provider caches next to its credentials (connectors.token_path),
# copied with them under these (older) names.
PROVIDER_TOKENS = ("blink", "govee-app")


def _infer_node():
    """scanner, hub or web: `node` in the config (NETINV_NODE), else what this
    copy does: a sync target, it scans; an agent URL, the Pi's agent. An
    agent token alone is held by the Pi (its dashboard) and by the server
    the agent feeds; only the Pi has an address on the home network."""
    n = (_cfg("node", "NETINV_NODE", "") or "").strip().lower()
    if n in ("scanner", "hub", "web"):
        return n
    if SYNC_TARGET:
        return "scanner"
    if AGENT_URL:
        return "hub"
    try:
        if not agent_token():
            return "scanner"
    except Exception:  # noqa: BLE001
        return "scanner"
    # "web" lets signed-in editors store accounts, so it takes a positive
    # answer: an outgoing address, and not a home one. No answer: the Pi.
    return "web" if _on_home_network() is False else "hub"


def node_label(node):
    import sources
    return sources.NODE_LABELS.get(node, node)


def src_here(src):
    """Whether src runs on its own schedule on this copy: on (not turned off
    or paused on the Sources page) and assigned here. Check now runs a
    source that is off all the same."""
    import sources
    return sources.runs_here(src, SOURCES_CSV, NODE)


def src_on(src):
    """Whether src is on, on whichever copy runs it."""
    import sources
    return sources.active(src, SOURCES_CSV)


def sources_off():
    """{source: 'off' | 'paused'}."""
    import sources
    return sources.inactive(SOURCES_CSV)


def source_catalog():
    """Every source the Sources page lists, built-in ones first."""
    import connectors
    return list(dict.fromkeys([*BUILTIN_ORDER, "email", *connectors.PROVIDERS]))


def credential_fields(src):
    """[(field, is_secret, prompt)] for src; [] when it needs no account."""
    import connectors
    if src == "gateway":
        return GATEWAY_FIELDS
    if src == "email":
        return EMAIL_FIELDS + EMAIL_OPTIONAL
    return list(connectors.PROVIDERS.get(src) or [])


# Account fields a source can do without ("send as" defaults to the login).
OPTIONAL_FIELDS = {"from"}


def _gateway_in_keychain():
    import connectors
    return connectors._keychain()


def gateway_creds():
    """(user, password) for the gateway without asking: the environment,
    this Mac's Keychain, or this copy's credential store."""
    import connectors
    user, pw = os.environ.get("NETINV_ROUTER_USER"), os.environ.get("NETINV_ROUTER_PASS")
    if user and pw:
        return user, pw
    if _gateway_in_keychain():
        return keychain_creds()
    return (connectors.kc_get("gateway", "user") or "admin",
            connectors.kc_get("gateway", "password"))


def credential_stored(src, field):
    import connectors
    if src == "gateway":
        if _gateway_in_keychain():
            user, pw = keychain_creds()
            return bool(user if field == "user" else pw)
        return bool(connectors.kc_get("gateway", field))
    return bool(connectors.kc_get(src, field))


_STORED = {}                             # (kind, src, field) -> (when, Keychain state, answer)


def _remembered(kind, src, field, ask):
    """ask(src, field) for the pages that poll. On a Mac each answer costs a
    `security` process (Sources needs about 50), so it is kept until the
    Keychain changes, 10 minutes at most; a 'no' for one minute, because a
    locked Keychain says that too. Never given a secret to keep."""
    import connectors
    if not connectors._keychain():
        return ask(src, field)
    try:
        st = os.stat(os.path.expanduser("~/Library/Keychains/login.keychain-db"))
        state = (connectors.KC_CHANGES[0], st.st_mtime_ns, st.st_size)
    except OSError:
        state = (connectors.KC_CHANGES[0],)
    now, had = time.monotonic(), _STORED.get((kind, src, field))
    if had and had[1] == state and now - had[0] < (600 if had[2] else 60):
        return had[2]
    got = ask(src, field)
    _STORED[(kind, src, field)] = (now, state, got)
    return got


def _credential_value(src, field):
    """A stored non-secret field (an account email, a URL)."""
    import connectors
    if any(f == field and secret for f, secret, _p in credential_fields(src)):
        return ""
    if src == "gateway":
        return gateway_creds()[0] or ""
    return connectors.kc_get(src, field) or ""


def _bluetooth_here():
    if sys.platform == "darwin":
        return True
    try:
        return bool(os.listdir("/sys/class/bluetooth"))
    except OSError:
        return False


def _on_home_network():
    """Whether this machine has an address on SUBNET (a UDP 'connect' sends
    nothing; it only picks the outgoing address). None when it can't tell."""
    import ipaddress
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((ROUTER_HOST, 9))
            return ipaddress.ip_address(s.getsockname()[0]) in ipaddress.ip_network(SUBNET,
                                                                                    strict=False)
    except (OSError, ValueError):
        return None


def check_public_url(url):
    """The website fetches only https URLs whose host resolves to public
    addresses: an editor's account URL must not point it at the server's own
    network (other containers, the cloud's metadata service). Raises
    ValueError. The fetch itself connects only to the address checked, and
    checks each redirect (connectors.PUBLIC_ONLY)."""
    import connectors
    return connectors.check_public_url(url)


def node_info():
    """What this copy can run, for nodes.json: libraries, home network,
    Bluetooth, traffic capture, and which credential fields it holds
    (names, never values)."""
    import importlib.util
    import connectors
    import sources
    libs = {}
    for m in sources.LIBS:
        try:
            libs[m] = importlib.util.find_spec(m) is not None
        except (ImportError, ValueError):
            libs[m] = False
    provs = {p: f for p, f in connectors.PROVIDERS.items() if f}
    provs["gateway"] = GATEWAY_FIELDS
    provs["email"] = EMAIL_FIELDS + EMAIL_OPTIONAL
    setup = {}
    for p, fl in provs.items():
        try:
            setup[p] = [f for f, _s, _x in fl if _remembered("stored", p, f, credential_stored)]
        except Exception:  # noqa: BLE001  (a locked Keychain says nothing is stored)
            setup[p] = []
    lan = _on_home_network()
    return {"label": node_label(NODE), "version": running_version() or "", "libs": libs,
            "lan": bool(lan), "ble": bool(libs.get("bleak")) and _bluetooth_here(),
            "traffic": traffic_can_run(), "setup": setup,
            # for the Traffic page's "where it runs": a name and home address
            # (never an ssh user or path), and how this copy captures
            "host": socket.gethostname().split(".")[0][:40],
            "ip": _lan_ip() if lan else "",
            "capture": _capture_how(), "traffic_every": TRAFFIC_EVERY if traffic_can_run() else "",
            "email": can_send_email()}


def _capture_how():
    """How this copy takes a traffic sample, in words for the page."""
    v = (TRAFFIC_VIA or "").strip()
    if v == "sudo":
        return "captures on this machine (sudo)"
    if v and v not in ("local", "-"):
        return f"starts each capture on {v.split('@')[-1]} over ssh, and analyses it here"
    if v or (hasattr(os, "geteuid") and os.geteuid() == 0):
        return "captures on this machine"
    return ""


def write_node_info():
    import sources
    try:
        sources.put_node(node_info(), NODES_JSON, NODE)
    except Exception as e:  # noqa: BLE001
        warn(f"nodes.json: {e}")


def may_set_credentials(addr, headers):
    """Who may store or delete accounts on this copy: whoever sits at it
    (this machine), and on the website the signed-in editors, since the
    sources it runs can only get their accounts there. The Pi gets its
    accounts from the Mac (Copy to the Pi) or its own command line."""
    if _local_client(addr, headers):
        return True
    return NODE == "web" and can_edit(addr, headers)[0]


def set_credentials(src, values):
    """Store src's credentials on this copy from {field: value}; a blank
    value keeps the stored one. Changing where they go (a URL, an account)
    needs the secrets typed again, so a stored token can't be sent to a
    new address by someone who never knew it. Returns the fields written.
    Raises ValueError."""
    import connectors
    fields = credential_fields(src)
    if not fields:
        raise ValueError(f"{src} needs no account")
    if not isinstance(values, dict):
        raise ValueError("fields must be an object")
    names = [f for f, _s, _p in fields]
    unknown = set(values) - set(names)
    if unknown:
        raise ValueError("unknown field(s): " + ", ".join(sorted(map(str, unknown))))
    vals = {}
    for k, v in values.items():
        v = str(v if v is not None else "").strip()
        if not v:
            continue
        if len(v) > 4096 or any(ord(c) < 32 for c in v):
            raise ValueError(f"{k}: one line of at most 4096 characters")
        vals[k] = v
    if NODE == "web":                   # see check_public_url
        for k in ("url",):
            if k in vals:
                check_public_url(vals[k])
    if src == "gateway" and "user" not in vals and not credential_stored(src, "user"):
        vals["user"] = "admin"          # the gateway's usual login
    missing = [f for f in names if f not in vals and f not in OPTIONAL_FIELDS
               and not credential_stored(src, f)]
    if src == "email" and NODE == "web" and vals.get("smtp_host"):
        import connectors           # a public server only: see smtp_connect
        connectors._public_addresses(vals["smtp_host"], int(vals.get("smtp_port") or 587))
    if missing:
        raise ValueError("still needed: " + ", ".join(missing))
    moved = [f for f, s, _p in fields
             if not s and f in vals and credential_stored(src, f)
             and vals[f] != _credential_value(src, f)]
    retype = [f for f, s, _p in fields if s and f not in vals]
    if moved and retype:
        raise ValueError(f"changing {', '.join(moved)} needs {', '.join(retype)} typed again")
    if src == "gateway" and _gateway_in_keychain():
        user, pw = keychain_creds()
        try:
            store_router_creds(vals.get("user") or user or "admin", vals.get("password") or pw)
        except RuntimeError as e:
            raise ValueError(f"the Keychain refused: {e}") from e
    else:
        for k in names:                 # in field order
            if k in vals:
                try:
                    connectors.kc_set(src, k, vals[k])
                except OSError as e:
                    raise ValueError(f"not stored: {e}") from e
    write_node_info()
    return [k for k in names if k in vals]


def delete_source(src):
    """Forget src's account on this copy: its stored credentials and its
    status. Other copies keep theirs."""
    import connectors
    import health
    fields = credential_fields(src)
    if not fields:
        raise ValueError(f"{src} has no account to delete; turn it off instead")
    if src == "gateway" and _gateway_in_keychain():
        subprocess.run(["security", "delete-internet-password", "-s", ROUTER_HOST],
                       capture_output=True, text=True)
    else:
        for f, _s, _p in fields:
            connectors.kc_delete(src, f)
    if src in PROVIDER_TOKENS and os.path.exists(connectors.token_path(src)):
        os.remove(connectors.token_path(src))
    health.forget(SOURCE_HEALTH, src)
    write_node_info()


def credentials_bundle(src):
    """{creds, tokens} for src, the shape creds-import reads."""
    import connectors
    if src == "gateway":
        user, pw = gateway_creds()
        got = {"user": user or "admin", "password": pw} if pw else {}
    else:
        got = {f: v for f, _s, _p in credential_fields(src) if (v := connectors.kc_get(src, f))}
    if not got:
        raise ValueError(f"{src} isn't set up on this copy")
    out = {"creds": {src: got}, "tokens": {}}
    if src in PROVIDER_TOKENS and os.path.exists(connectors.token_path(src)):
        with open(connectors.token_path(src)) as f:
            out["tokens"][connectors.TOKEN_NAMES[src]] = f.read()
    return out


def copy_credentials_to_hub(src):
    """Store src's account on the Pi too, over the sync's ssh link (piped,
    never in a file in transit). Only from the scanner."""
    import sync
    if NODE != "scanner" or not SYNC_TARGET:
        raise ValueError("only the Mac that syncs to the Pi can copy an account to it")
    tgt = sync.target(SYNC_TARGET, SYNC_KEY)
    if not isinstance(tgt, sync.SshTarget):
        raise ValueError("the sync target isn't reached over ssh")
    out = tgt._run("creds-import", stdin=json.dumps(credentials_bundle(src)))
    # the Pi's sources service writes nodes.json within 10 minutes; say so now
    return out.strip()[-200:]


def _reported_by_runner(nodes):
    """On the Pi, what it can run is what its sources service reports
    (nodes.json): the dashboard process has neither its settings (traffic
    via sudo) nor its sandbox, so its own view would be wrong."""
    return NODE == "hub" and NODE in nodes


def api_sources(local=False, editor=False, relay=None):
    """GET /api/sources: every source, whether it's on, where it runs,
    whether each copy can run it and holds its account, and how it's
    working. Stored non-secret values (an account email, a URL) only to
    someone at this machine (local); secrets never."""
    import connectors
    import health
    import sources
    import store
    nodes = sources.load_nodes(NODES_JSON)
    me = dict(node_info(), node=NODE, at=now_stamp().replace(" ", "T"))
    if not _reported_by_runner(nodes):
        nodes[NODE] = me
    rows = sources.load(SOURCES_CSV)
    hl = {h["source"]: h for h in health.summary(SOURCE_HEALTH, off=sources_off())}
    pending = {r["Source"]: r["Requested"]
               for r in store.read_rows(REFRESH_REQUESTS, REFRESH_FIELDS)}
    may_set = bool(local or (editor and NODE == "web"))

    def ready(fields, stored):
        if not fields:
            return "builtin"
        need = [f for f, _s, _p in fields if f not in OPTIONAL_FIELDS]
        have = [f for f in need if f in stored]
        return "ready" if len(have) == len(need) else "partial" if stored else "none"
    out = []
    for src in source_catalog():
        fields = credential_fields(src)
        names = [f for f, _s, _p in fields]
        row = rows.get(src) or {}
        run = sources.runner(src, row)
        if src == "email" and not (row.get("RunsOn") or "").strip():
            run = ""                     # each copy sends its own
        where = []
        for n in sources.NODE_NAMES:
            info = nodes.get(n)
            ok, why = sources.can_run(src, dict(info or {}, node=n) if info else None)
            stored = set((info or {}).get("setup", {}).get(src) or []) & set(names)
            where.append({"node": n, "label": node_label(n), "can": ok, "why": why,
                          "setup": ready(fields, stored) if info else "unknown",
                          "heard": (info or {}).get("at", "")})
        mine = set(me["setup"].get(src) or []) & set(names)
        by_node = {n: sorted(set((nodes.get(n) or {}).get("setup", {}).get(src) or [])
                             & set(names)) for n in sources.NODE_NAMES if n in nodes}
        rl = (relay or {}).get(src)
        out.append({
            "fields_by_node": by_node, "relay": rl,
            "source": src, "label": health.LABELS.get(src, src),
            "about": sources.ABOUT.get(src, ""), "account": bool(fields),
            "fixed": src in sources.FIXED, "runs_on": run,
            "runs_on_label": node_label(run) if run else "each copy",
            "where": where,
            "setup": next((w["setup"] for w in where if w["node"] == run),
                          ready(fields, mine)),
            "setup_here": ready(fields, mine),
            "fields": [dict({"name": f, "secret": s, "prompt": p, "set": f in mine},
                            **({"value": _remembered("value", src, f, _credential_value)}
                               if local and not s and f in mine else {}))
                       for f, s, p in fields],
            "state": sources.state(row), "paused_until": row.get("PausedUntil", ""),
            "note": row.get("Note", ""), "updated": row.get("Updated", ""),
            "by": row.get("By", ""),
            "health": hl.get(src), "refreshable": refreshable(src),
            "pending": pending.get(src, ""),
            "battery": src in connectors.BATTERY_READERS or src == "ble"})
    return {"sources": out, "node": NODE, "node_label": node_label(NODE),
            "can_credential": may_set,
            # the website passes accounts on to the Pi (relay_take)
            "can_relay": bool(editor and NODE == "web"),
            "can_copy": bool(local and NODE == "scanner" and SYNC_TARGET and "@" in SYNC_TARGET),
            "nodes": [dict(nodes[n], node=n, label=node_label(n)) for n in sources.NODE_NAMES
                      if n in nodes],
            "pauses": list(sources.PAUSES), "now": now_stamp().replace(" ", "T")}


# --------------------------------------------------------------------------- #
# Sync to apps: push netinventory's names and rooms to Tuya, Kasa, Home
# Assistant or SmartThings, from the website, on the copy that holds the
# account (the Sources page's Runs on), with a preview first
# --------------------------------------------------------------------------- #
PUSH_REQUESTS = os.path.join(DATA_DIR, "push_requests.csv")
PUSH_FIELDS = ("Id", "App", "Mode", "Device", "Apply", "CreateAreas", "Requested", "By")
PUSH_RESULTS = os.path.join(DATA_DIR, "push_results.json")
PUSH_KEEP = 20
# app -> mode -> what it does (the `netinv home push` it runs)
PUSH_MODES = {
    "tuya": {"names": "Rename devices to netinventory's names",
             "rooms": "Put each device in its room (creating rooms as needed)"},
    "kasa": {"names": "Rename Kasa plugs to netinventory's names"},
    "ha": {"names": "Set each device's name and area",
           "areas": "Set areas only (keep Home Assistant's names)"},
    "smartthings": {"rooms": "Put each device in its room (creating rooms as needed)"},
}


def push_argv(app, mode, apply, device="", create_areas=False):
    """The `netinv home push` argv for a request: a fixed program, options
    only from PUSH_MODES, a device as --device=VALUE (never read as an option)."""
    if mode not in PUSH_MODES.get(app, {}):
        raise ValueError("unknown app or mode")
    argv = [sys.executable, os.path.join(HERE, "netinv.py"), "home", "push", f"--to={app}"]
    if mode in ("rooms", "areas"):
        argv.append("--rooms-only")
    if not apply:
        argv.append("--dry-run")
    if device:
        argv.append(f"--device={device}")
    if create_areas and app == "ha":
        argv.append("--create-areas")
    return argv


@store.locked
def request_push(app, mode, apply=False, device="", create_areas=False, who=""):
    """Ask the copy that runs app to preview (or apply) a push. Returns its id."""
    import secrets
    device = " ".join(str(device or "").split())[:80]
    if any(ord(ch) < 32 for ch in device):
        raise ValueError("device: one line")
    push_argv(app, mode, apply, device, create_areas)            # validates
    rows = store.read_rows(PUSH_REQUESTS, PUSH_FIELDS)
    rid = secrets.token_hex(6)
    rows.append({"Id": rid, "App": app, "Mode": mode, "Device": device,
                 "Apply": "yes" if apply else "", "CreateAreas": "yes" if create_areas else "",
                 "Requested": now_stamp().replace(" ", "T"), "By": str(who or "")[:80]})
    store.write_rows(PUSH_REQUESTS, PUSH_FIELDS, rows[-50:])
    return rid


@store.locked
def _put_push_result(rid, entry):
    import sources
    d = sources._load_json(PUSH_RESULTS)
    d[rid] = entry
    keep = sorted(d, key=lambda k: str((d[k] or {}).get("at", "")))[-PUSH_KEEP:]
    store.write_text(PUSH_RESULTS, json.dumps({k: d[k] for k in keep}, indent=1, sort_keys=True))


def _push_redact(app, line):
    """A line of push output with this copy's stored credential values for
    app (and anything that looks like a bearer token or URL password) hidden."""
    import connectors
    try:
        secrets_ = [v for v in (connectors.creds(app) or {}).values() if len(str(v)) >= 6]
    except Exception:  # noqa: BLE001
        secrets_ = []
    for v in sorted(secrets_, key=len, reverse=True):
        line = line.replace(str(v), "[hidden]")
    line = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}", r"\1[hidden]", line)
    return re.sub(r"(://[^/\s:@]+:)[^@\s/]+@", r"\1[hidden]@", line)


def push_requests_pass():
    """Run the previews and pushes asked of this copy (it runs that app),
    one at a time, and keep what each printed for the page."""
    rows = store.read_rows(PUSH_REQUESTS, PUSH_FIELDS)
    mine = [r for r in rows if r["App"] in PUSH_MODES and check_node(r["App"]) == NODE]
    if not mine:
        return 0
    ids = {r["Id"] for r in mine}
    with store.LOCK:
        store.write_rows(PUSH_REQUESTS, PUSH_FIELDS, [
            r for r in store.read_rows(PUSH_REQUESTS, PUSH_FIELDS) if r["Id"] not in ids])
    for r in mine:
        apply = r["Apply"] == "yes"
        base = {"app": r["App"], "mode": r["Mode"], "device": r["Device"], "apply": apply,
                "by": r["By"], "requested": r["Requested"], "node": NODE}
        try:
            argv = push_argv(r["App"], r["Mode"], apply, r["Device"], r["CreateAreas"] == "yes")
        except ValueError as e:
            _put_push_result(r["Id"], dict(base, ok=False, lines=[str(e)],
                                           at=now_stamp().replace(" ", "T")))
            continue
        log(f"{'pushing' if apply else 'previewing'} {r['App']} {r['Mode']} "
            f"(asked by {r['By'] or '?'})")
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=300, cwd=HERE)
            # stderr: its last lines only (a library's traceback says little and
            # could quote more than it should)
            err = [ln for ln in p.stderr.splitlines() if ln.strip()][-3:]
            out = p.stdout.splitlines() + err
            ok = p.returncode == 0
        except subprocess.TimeoutExpired:
            out, ok = ["stopped after 5 minutes"], False
        lines = [_push_redact(r["App"], re.sub(r"\x1b\[[0-9;]*m", "", ln).rstrip())[:300]
                 for ln in out if ln.strip()]
        _put_push_result(r["Id"], dict(base, ok=ok, lines=lines[-300:],
                                       at=now_stamp().replace(" ", "T")))
    return len(mine)


def api_push(editor=False):
    """GET /api/push: what can be pushed where, what's waiting, the latest
    results. Who asked and what each printed only for editors (and this
    machine); others, and the read-only snapshot, see the outcome."""
    import health
    import sources
    nodes = sources.load_nodes(NODES_JSON)
    rows = sources.load(SOURCES_CSV)
    apps = []
    for app, modes in PUSH_MODES.items():
        run = check_node(app)
        stored = set((nodes.get(run) or {}).get("setup", {}).get(app) or [])
        need = [f for f, _s, _p in credential_fields(app)]
        apps.append({"app": app, "label": health.LABELS.get(app, app),
                     "modes": [{"mode": m, "label": lbl} for m, lbl in modes.items()],
                     "runs_on": run, "runs_on_label": node_label(run),
                     "state": sources.state(rows.get(app)),
                     "ready": not need or set(need) <= stored or (run == NODE and all(
                         credential_stored(app, f) for f in need))})
    results = sorted(({"id": k, **v} for k, v in sources._load_json(PUSH_RESULTS).items()
                      if isinstance(v, dict)), key=lambda x: str(x.get("at", "")), reverse=True)
    pending = store.read_rows(PUSH_REQUESTS, PUSH_FIELDS)
    if not editor:
        results = [{k: v for k, v in r.items() if k not in ("lines", "by")} for r in results]
        pending = [{k: v for k, v in p.items() if k != "By"} for p in pending]
    return {"apps": apps, "pending": pending, "results": results, "editor": bool(editor),
            "now": now_stamp().replace(" ", "T")}


def runs_checks_here():
    """Whether this copy is the one that scans."""
    return NODE == "scanner"


@store.locked
def request_refresh(src, who=""):
    """Leave a request for the copy that runs src (refresh_requests.csv,
    which syncs everywhere); '*' asks every copy to read all its sources."""
    import store
    if src != "*" and not refreshable(src):
        raise ValueError(f"{src} can't be checked on demand")
    keys = ["*", "*hub", "*web"] if src == "*" else [src]
    rows = [r for r in store.read_rows(REFRESH_REQUESTS, REFRESH_FIELDS) if r["Source"] not in keys]
    for k in keys:
        rows.append({"Source": k, "Requested": now_stamp().replace(" ", "T"), "By": who[:80]})
    store.write_rows(REFRESH_REQUESTS, REFRESH_FIELDS, rows)


def _request_mine(key):
    """Whether this copy answers the request row `key`."""
    if key.startswith("*"):
        return key == "*" + ("" if NODE == "scanner" else NODE)
    return refreshable(key) and check_node(key) == NODE


def refresh_requests_pass(master=None):
    """Run what was asked for this copy on the Status and Sources pages, then
    clear those rows (the others wait for their copy). Returns None when
    nothing was asked here, else whether every source should be read now."""
    import store
    with store.LOCK:
        rows = store.read_rows(REFRESH_REQUESTS, REFRESH_FIELDS)
        mine = [r for r in rows if _request_mine(r["Source"])]
        if not mine:
            return None
        store.write_rows(REFRESH_REQUESTS, REFRESH_FIELDS, [r for r in rows if r not in mine])
    everything = any(r["Source"].startswith("*") for r in mine)
    todo = {r["Source"] for r in mine if not r["Source"].startswith("*")}
    if everything:
        todo |= {s for s in source_catalog() if refreshable(s) and src_here(s)
                 and s not in ("traffic",)}
        if NODE == "scanner":
            todo.add("code")
    for src in sorted(todo):
        log(f"checking {src} now (asked on the Status page)")
        try:
            refresh_source(src, master)
        except Exception as e:  # noqa: BLE001
            warn(f"check {src}: {e}")
    return everything


def api_status():
    """GET /api/status: every source and how it's doing, the ones never
    read, the internet, this copy's code and backups, pending requests."""
    import connectors
    import health
    import status
    import store
    pending = {r["Source"]: r["Requested"]
               for r in store.read_rows(REFRESH_REQUESTS, REFRESH_FIELDS)}
    sources = health.summary(SOURCE_HEALTH, off=sources_off())
    for s in sources:
        s["refreshable"] = refreshable(s["source"])
        s["pending"] = pending.get(s["source"], "")
        s["runs_on"] = node_label(check_node(s["source"])) if s["source"] != "scan" else ""
    seen = {s["source"] for s in sources}
    unused = [{"source": p, "label": health.LABELS.get(p, p)}
              for p in connectors.PROVIDERS if p not in seen and p != "kasa"]
    return {"sources": sources, "unused": unused, "pending_all": pending.get("*", ""),
            "internet": status.internet_summary(INTERNET_JSON),
            "version": running_version(), "runs_here": runs_checks_here(),
            "node": NODE, "node_label": node_label(NODE),
            "backups": status.list_backups(BACKUP_DIR)[:BACKUP_KEEP_DAYS + 5],
            "now": now_stamp().replace(" ", "T")}


HEALTH_TOLD = os.path.join(DATA_DIR, ".health_told.json")   # this copy's, never synced


def alerts_elsewhere(src):
    """Whether the copy that runs src tells about it itself: it isn't this
    one, and it can send email (nodes.json). Then this copy stays quiet,
    so nothing is told twice."""
    import sources
    node = check_node(src)
    if node == NODE:
        return False
    return bool((sources.load_nodes(NODES_JSON).get(node) or {}).get("email"))


def alert_sources():
    """The sources this copy tells about: the ones it runs, and on the
    scanner also those whose copy can't send email."""
    import health
    out = set()
    for src in health.load(SOURCE_HEALTH):
        node = check_node(src)
        if node == NODE or (NODE == "scanner" and not alerts_elsewhere(src)):
            out.add(src)
    return out


def health_alerts(do_email=False, do_notify=False):
    """Tell once when a data source has been failing for a day (health.py),
    for the sources this copy tells about (alert_sources)."""
    import health
    mine = alert_sources()
    off = dict(sources_off())
    off.update({s: "elsewhere" for s in health.load(SOURCE_HEALTH) if s not in mine})
    # Which failures this copy has told about, kept here: the "alerted" mark
    # in source_health.json can be replaced by another copy's newer entry
    # when they sync, and the same failure must not be told twice.
    import status
    told = status.load_json(HEALTH_TOLD)
    for a in health.due_alerts(SOURCE_HEALTH, off=off):
        if told.get(a["source"]) == a["failing_since"]:
            continue
        told[a["source"]] = a["failing_since"]
        store.write_text(HEALTH_TOLD, json.dumps(told, indent=1, sort_keys=True))
        title = f"netinventory: {a['label']} has stopped working"
        body = (f"{a['label']} has been failing since {a['failing_since'].replace('T', ' ')}"
                + (f" (last worked {a['last_ok'].replace('T', ' ')})" if a["last_ok"] else "")
                + f".\n\n{a['message'] or 'No reason given.'}\n\nUntil it is fixed, what "
                  "netinventory shows from it is out of date.")
        log(f"alert {title}: {a['message']}")
        if do_notify:
            notify(title, a["message"] or "failing for a day")
        if do_email:
            ok, msg = send_email(title, body)
            if not ok:
                warn(f"health alert email: {msg}")


def monitor_pass(master, seen_online=None, *, do_email=False, do_notify=False,
                 cloud="auto", lan_checked=True):
    """Check the enabled monitors once and deliver what crossed a threshold.
    seen_online: MACs a sweep just saw (watch); None probes each device
    itself. lan_checked=False: the sweep heard nobody, so LAN presence isn't
    judged this pass (see monitor.run). cloud: 'auto' asks the battery clouds every MONITOR_CLOUD_EVERY,
    'now' always, 'skip' never. Returns [(device, kind, message)]."""
    import home
    import monitor
    mons = [m for m in monitor.load(MONITORS_CSV) if monitor.enabled(m)]
    if not mons:
        return []
    state = monitor.load_state(MONITOR_STATE)
    meta = state.setdefault("_meta", {})
    now = dt.datetime.now().replace(microsecond=0)
    last = monitor._parse(meta.get("cloud_at"))
    every = monitor.parse_duration(MONITOR_CLOUD_EVERY) or 3600
    wants_cloud = any(m["BatteryBelow"] or monitor.check_of(m, monitor.rows_for(m, master))
                      in ("cloud", "ble") for m in mons)
    readings = None
    if wants_cloud and (cloud == "now" or (cloud == "auto" and (
            last is None or (now - last).total_seconds() >= every))):
        import connectors
        readings = connectors.batteries(report=source_ok, ble_keep=ble_watched())
        meta["cloud_at"] = monitor._iso(now)
        print(f"  monitors: {sum(not r.get('presence') for r in readings)} battery reading(s) "
              f"from the clouds")
    home_rows = home.load_home(HOME_CSV)
    before = {k: dict(v.get("battery") or {}) for k, v in state.items() if k != "_meta"}
    alerts = monitor.run(mons, master, state, readings, home_rows=home_rows, now=now,
                         seen_online=seen_online, arp=arp_table(), lan_checked=lan_checked)
    if readings is not None:
        record_battery_levels(before, {k: v.get("battery") for k, v in state.items()
                                       if k != "_meta"})
        auto_track_batteries(master, readings, home_rows, meta, now)
    # forget devices taken out of monitors.csv
    names = {m["Device"] for m in monitor.load(MONITORS_CSV)}
    for k in [k for k in state if k != "_meta" and k not in names]:
        del state[k]
    # An alert counts as sent only once it is: one that couldn't be emailed
    # waits in the state and goes with the next pass (the 'alerted' flags
    # stop it being raised again, so without this it would be lost).
    pending = meta.pop("undelivered", []) if do_email else []
    failed = deliver_monitor_alerts(alerts, master, home_rows, do_email, do_notify,
                                    pending=pending)
    if failed:
        meta["undelivered"] = failed[-50:]
    monitor.save_state(MONITOR_STATE, state)
    return alerts


@store.locked
def auto_track_batteries(master, readings, home_rows, meta, now):
    """Every smart-home battery device gets tracked: a cloud pass that hears
    a battery no monitor names (a new Zigbee sensor in Home Assistant, an
    ecobee room sensor, a Govee Bluetooth sensor) adds its monitor at the
    default threshold (monitor.auto_track; never phones or laptops).
    monitors.csv is read right before it is written (it is edited by hand
    too). meta['auto_tracked'] keeps when each was added, for the Batteries
    page's 'new' mark. Returns the names added."""
    import monitor
    if not AUTO_TRACK_BATTERIES:
        return []
    fresh = monitor.load(MONITORS_CSV)
    rows = monitor.auto_track(master, [r for r in readings if not r.get("presence")], fresh,
                              home_rows, local_macs())
    if not rows:
        return []
    monitor.save(MONITORS_CSV, fresh + [m for m, _ in rows])
    added = meta.setdefault("auto_tracked", {})
    for m, why in rows:
        added[m["Device"]] = monitor._iso(now)
        log(f"battery: now tracking {m['Device']} ({why})")
        print(f"  monitors: now tracking {m['Device']}'s battery ({why})")
    return [m["Device"] for m, _ in rows]


@store.locked
def record_battery_levels(before, after):
    """Append changed battery levels to battery_history.csv, and log a
    detected replacement when a level jumps from low to high."""
    import battery
    log = battery.load_log(BATTERY_LOG, include_deleted=True)
    hist = battery.load_history(BATTERY_HISTORY)
    new_hist, new_log = battery.record_levels(log, hist, before, after)
    if new_hist:
        battery._write(BATTERY_HISTORY, battery.HISTORY_FIELDS, hist)
    if new_log:
        battery.save_log(BATTERY_LOG, log)
        for e in new_log:
            print(f"    + battery log: {e['Device']}: {e['Notes']}")


def battery_backfill(days=None, dry_run=False, log_fn=print):
    """Fill battery_history.csv from Home Assistant's recorder: for each
    monitored device whose battery comes from HA, the level changes HA saw
    that our history missed (the scanner was off, asleep or blind). Returns
    {device: rows added (or that would be, with dry_run)}. Changes are
    history only: no replacement is logged from a backfill."""
    import battery
    import connectors
    import monitor
    c = connectors.creds("ha")
    if c is None:
        log_fn("  ha is not configured; run: netinv set-cloud ha")
        return {}
    days = days or battery.BACKFILL_DAYS
    state = monitor.load_state(MONITOR_STATE)
    from_ha = {k for k, v in state.items() if k != "_meta" and isinstance(v, dict)
               and (v.get("battery") or {}).get("provider") == "ha"}
    master = load_master()
    import home
    home_rows = home.load_home(HOME_CSV)
    readings = [r for r in connectors.battery_ha(c) if r.get("entity") and not r.get("presence")]
    want = {}
    for m in monitor.load(MONITORS_CSV):
        if m["Device"] in from_ha:
            rd = monitor.match_reading(m, monitor.rows_for(m, master), readings, home_rows)
            if rd:
                want[m["Device"]] = rd["entity"]
    pts = connectors.ha_battery_history(c, set(want.values()), days=days)
    hist = battery.load_history(BATTERY_HISTORY)
    added = {}
    for dev, eid in sorted(want.items()):
        new = battery.backfill_points(hist, dev, pts.get(eid, []))
        if new:
            added[dev] = new
            hist += new
            log_fn(f"  {dev}: {len(new)} level change(s) from Home Assistant "
                   f"({', '.join(r['Time'][:16].replace('T', ' ') + ' ' + r['Pct'] + '%' for r in new[:4])}"
                   f"{'…' if len(new) > 4 else ''})")
    if added and not dry_run:
        hist.sort(key=lambda h: h["Time"])
        battery._write(BATTERY_HISTORY, battery.HISTORY_FIELDS, hist)
    log_fn(f"  backfill: {sum(map(len, added.values()))} row(s) for {len(added)} of "
           f"{len(want)} Home Assistant battery device(s)"
           + (" (dry run: nothing written)" if dry_run and added else ""))
    return added


def ble_watched():
    """Bluetooth names a monitor watches ('ble=H5043_7038', or a Check=ble
    row's own name): the scan keeps these even if they don't look like
    smart-home kit (connectors.ble_smart_home)."""
    import monitor
    out = set()
    for m in monitor.load(MONITORS_CSV):
        prov, _, name = (m.get("Match") or "").partition("=")
        if prov.strip() == "ble" and name.strip():
            out.add(name.strip())
        elif (m.get("Check") or "").strip() == "ble":
            out.add(m["Device"])
    return out


def battery_levels():
    """{device: battery reading} from the monitors' last pass."""
    import monitor
    return {k: v["battery"] for k, v in monitor.load_state(MONITOR_STATE).items()
            if k != "_meta" and isinstance(v, dict) and v.get("battery")}


def battery_status(device, mon, state):
    """Whether a battery device answered the monitors' last pass: online
    True / False / None (not checked: no enabled monitor, or never run) and,
    when offline, since when (its last good check, else when it was first
    missed). A Blink camera can say battery 'ok' and still be offline, and a
    Tuya lock's level is its cloud's last cached one, so the page shows both."""
    st = state.get(device)
    if not mon or mon.get("Enabled", "yes") != "yes" or not isinstance(st, dict) or "up" not in st:
        return {"online": None, "offline_since": ""}
    up = bool(st["up"])
    return {"online": up,
            "offline_since": "" if up else st.get("last_ok") or st.get("missing_since", "")}


# Battery reading providers as home.csv app keys (AppNames / Native).
READING_APP = {"tuya": "smartlife", "govee-app": "govee", "ble": "govee",
               "blink": "blink", "flume": "flume", "ha": "ha", "waterguru": "waterguru"}


def find_home_row(device, mon, provider, master, home_rows):
    """The home.csv row a battery device is, or None, with how it is known:
    (row, cloud_name, provider, network rows). Found by the monitor's name,
    then by the cloud name it is matched by (tuya=Garage door), then by that
    name under another app (HA relays SmartThings), then by its network row."""
    import home
    import monitor
    norm = monitor.norm
    via, _, cloud_name = ((mon or {}).get("Match") or "").partition("=")
    cloud_name = cloud_name.strip() if cloud_name.strip() not in ("", "*") else device
    provider = provider or via.strip()

    def names(h):
        return {(home.app_key(p), norm(n)) for p, n in home.parse_app_names(h["AppNames"]).items()}

    h = next((h for h in home_rows if h["Device"] and norm(h["Device"]) == norm(device)), None)
    if h is None:                         # exact provider and name: tuya=Garage door
        want = (home.app_key(READING_APP.get(provider, provider)), norm(cloud_name))
        h = next((h for h in home_rows if want in names(h)), None)
    if h is None:                         # same name under another app (HA relays SmartThings)
        h = next((h for h in home_rows if any(n == norm(cloud_name) for _, n in names(h))), None)
    net = monitor.rows_for(mon, master) if mon else []
    if h is None and net:                 # its network row's name
        devs = {norm(r["Device"]) for r in net if r["Device"]}
        h = next((h for h in home_rows if h["Device"] and norm(h["Device"]) in devs), None)
    return h, cloud_name, provider, net


def battery_details(device, mon, level, master, home_rows, device_rooms, rooms, apps):
    """What a battery device is, so two 'Garage door' entries can be told
    apart: {name, room, type, app, app_label, model, tracked} from its
    home.csv row (find_home_row), else the vendor app's room and a type
    guessed from its name. mon: its monitors.csv row or None; level: its
    battery reading. tracked: the monitor has a battery threshold."""
    import home
    h, cloud_name, provider, net = find_home_row(device, mon, (level or {}).get("provider", ""),
                                                 master, home_rows)
    h = h or {}
    known = lambda v: v if v and v != home.TODO else ""  # noqa: E731
    room = known(h.get("Room")) or known(home.app_room(cloud_name, device_rooms, rooms))
    typ = known(h.get("Type")) or known(home.guess_type({"Device": device})[0])
    app = home.app_key(h.get("Native", "")) if h.get("Native") else \
        home.app_key(READING_APP.get(provider, provider))
    if not app:                           # guessed from name, hostname, vendor ('U-Bolt' -> U-tec)
        app = home.guess_app(net[0] if net else {"Device": device}, apps)
    if app == home.NO_APP:
        app = ""
    label = next((a["Label"] for a in apps if a["Key"] == app), app)
    # 'Smart Life DY QSLOCK id eb0f...' -> 'Smart Life DY QSLOCK'
    model = re.sub(r"\s+(id|serial|eui)\s+\S+.*$", "", h.get("Description", "")) or \
        (level or {}).get("model", "")
    return {"name": h.get("Name") or device, "room": room, "type": typ,
            "app": app, "app_label": label, "model": model,
            "tracked": bool((mon or {}).get("BatteryBelow"))}


def set_battery_details(device, req):
    """Save what a battery device is from the Batteries page: name, room and
    type go to its home.csv row (the row already carrying that name, linked
    by its cloud name, or a new one when there is none: the Flume sensor, a
    Govee Bluetooth sensor), and 'tracked' turns its battery threshold on
    (20%) or off. Raises ValueError / KeyError. Returns its new details,
    with linked=True when it joined an existing row."""
    import battery
    import home
    import monitor
    mons = monitor.load(MONITORS_CSV)
    mon = next((m for m in mons if m["Device"] == device), None)
    # No monitor: a battery only ever logged by hand (a MyQ door sensor that
    # emails 'battery low'). It is on the Batteries page, so it can be named
    # and placed too; there is nothing to track, so 'tracked' is left alone.
    if mon is None and not any(r["Device"] == device for r in battery.load_log(BATTERY_LOG)) \
            and not any(h["Device"] == device for h in battery.load_history(BATTERY_HISTORY)):
        raise KeyError(f"'{device}' is not a battery device")
    rooms, types = home.load_rooms(ROOMS_CSV), home.load_types(TYPES_CSV)
    name = " ".join(str(req.get("name", "")).split())[:home.MAX_NAME + 30]
    room = home.clean_room(str(req.get("room", "")))
    typ = str(req.get("type", "")).strip().lower()
    canon = {r["Room"].lower(): r["Room"] for r in rooms}
    if room and room.lower() not in canon:
        raise ValueError(f"unknown room '{room}' (add it on the Rooms board first)")
    if typ and typ not in home.type_names(types):
        raise ValueError(f"unknown type '{typ}'")
    master = load_master()
    level = battery_levels().get(device) or {}
    rows = home.load_home(HOME_CSV)          # read right before writing: edited by hand too
    h, cloud_name, provider, _net = find_home_row(device, mon, level.get("provider", ""),
                                                  master, rows)
    app = home.app_key(READING_APP.get(provider, provider))
    linked = False
    if h is None and name:
        # Named like a device home.csv already has (a Bluetooth H5101 named
        # 'Office Humidor Thermometer', the Govee cloud's 'Display-Humidor'):
        # it is that device, so link its cloud name to that row, never a
        # second row with the same name. A key that row already uses for
        # another name falls back to the raw provider ('ble=H5101_4670').
        same = next((r for r in rows if monitor.norm(r["Name"]) == monitor.norm(name)), None)
        if same is not None:
            names = home.parse_app_names(same["AppNames"])
            key = next((k for k in (app, provider) if k and names.get(k, cloud_name) == cloud_name),
                       "")
            if key:
                names[key] = cloud_name
                same["AppNames"] = home.format_app_names(names)
                h, linked = same, True
    if h is None:
        h = {k: "" for k in home.HOME_FIELDS}
        h.update(Native=app, Description=level.get("model", "") or cloud_name,
                 AppNames=home.format_app_names({app or provider or "monitor": cloud_name}))
        rows.append(h)
    if not linked:                       # a linked row keeps its own spelling of the name
        h["Name"] = name or h["Name"] or device
    h["Room"] = canon.get(room.lower(), "") if room else h["Room"]
    h["Type"] = typ or h["Type"]
    home.write_csv(HOME_CSV, home.HOME_FIELDS, rows)
    if "tracked" in req and mon is not None:
        on = bool(req.get("tracked"))
        if on and not mon["BatteryBelow"]:
            mon["BatteryBelow"] = str(monitor.DEFAULT_BATTERY)
        elif not on:
            mon["BatteryBelow"] = ""
        monitor.save(MONITORS_CSV, mons)
    out = battery_details(device, mon, level or None, master, rows,
                          home.load_device_rooms(APP_ROOMS_CSV), rooms, home.load_apps(APPS_CSV))
    out["linked"] = linked
    return out


def api_batteries():
    """Every battery device with its level, last change and log, for
    GET /api/batteries and the Batteries page. Each device also carries
    what it is (name, room, type, app, model) for grouping."""
    import battery
    import home
    import monitor
    levels = battery_levels()
    mons = {m["Device"]: m for m in monitor.load(MONITORS_CSV)}
    log = battery.load_log(BATTERY_LOG)
    master, home_rows = load_master(), home.load_home(HOME_CSV)
    device_rooms, rooms = home.load_device_rooms(APP_ROOMS_CSV), home.load_rooms(ROOMS_CSV)
    apps = home.load_apps(APPS_CSV)
    details = {d: battery_details(d, m, levels.get(d), master, home_rows, device_rooms, rooms, apps)
               for d, m in mons.items()}
    # Battery devices: a threshold or a reading, or a lock (locks run on batteries
    # even when nothing reports the level, like the U-Bolt; log its changes by hand).
    devices = [d for d, m in mons.items() if not monitor.no_battery(m)
               and (m["BatteryBelow"] or d in levels or details[d]["type"] == "lock")]
    limits = battery_thresholds(mons)
    summaries = battery.summarize(devices, log, battery.load_history(BATTERY_HISTORY), levels,
                                  thresholds=limits)
    state = monitor.load_state(MONITOR_STATE)
    added = (state.get("_meta") or {}).get("auto_tracked") or {}
    week_ago = (dt.datetime.now() - dt.timedelta(days=7)).isoformat(timespec="seconds")
    for s in summaries:
        s.update(details.get(s["device"]) or battery_details(
            s["device"], None, levels.get(s["device"]), master, home_rows, device_rooms, rooms,
            apps))
        s.update(battery_status(s["device"], mons.get(s["device"]), state))
        # tracked by itself this week (auto_track_batteries): the page marks it new
        s["new"] = added.get(s["device"], "") if added.get(s["device"], "") >= week_ago else ""
        s["threshold"] = limits.get(s["device"]) or monitor.DEFAULT_BATTERY
        # offline for hours with a stale 'ok': show it as possibly dead, not 100%
        s["possibly_dead"] = battery.possibly_dead(s)
    summaries.sort(key=lambda s: not s["possibly_dead"])     # stable: worst first after
    return {"devices": summaries,
            "log": sorted(log, key=lambda r: (r["Date"], r["Updated"]), reverse=True),
            "events": list(battery.EVENTS),
            # for the Edit details form
            "rooms": [r["Room"] for r in rooms if r["Room"]],
            "types": home.type_names(home.load_types(TYPES_CSV))}


def battery_thresholds(mons):
    """{device: its BatteryBelow %} from monitors.csv rows (blank = default)."""
    out = {}
    for d, m in mons.items():
        try:
            out[d] = int(str(m.get("BatteryBelow", "")).strip().rstrip("%"))
        except ValueError:
            pass
    return out


def forecast_alerts(do_email=False, do_notify=False, ahead_days=7):
    """Remind once, about a week ahead, that a battery's forecast says it will
    reach its low level: time to buy batteries before the alarm."""
    import monitor
    state = monitor.load_state(MONITOR_STATE)
    told = state.setdefault("_meta", {}).setdefault("forecast_told", {})
    due = []
    for s in api_batteries()["devices"]:
        f = s.get("forecast")
        if f and f["days"] <= ahead_days and told.get(s["device"]) != f"{s['last_changed']}":
            told[s["device"]] = f"{s['last_changed']}"
            due.append((s, f))
    if not due:
        return []
    monitor.save_state(MONITOR_STATE, state)
    for s, f in due:
        title = f"netinventory: {s['device']} battery low by {f['date']}"
        msg = (f"{s['device']} is at {s['pct']}% and falling about {f['per_month']} points a month; "
               f"it should reach {f['at']}% around {f['date']}." + (f" It takes {s['battery']}." if s.get("battery") else ""))
        log(f"alert {title}")
        if do_notify:
            notify(title, msg)
        if do_email:
            send_email(title, msg)
    return due


def battery_reminders(do_email=False, do_notify=False, today=None):
    """Battery reminders (battery.reminders): a change coming due for a
    device with no level forecast, and a nudge to log a level for one whose
    levels are typed in. Each occasion is sent once: what was last sent per
    device and kind is kept in the monitors' state."""
    import battery
    import monitor
    today = today or dt.date.today().isoformat()
    state = monitor.load_state(MONITOR_STATE)
    told = state.setdefault("_meta", {}).setdefault("reminders_told", {})
    due = [r for r in battery.reminders(api_batteries()["devices"], today)
           if told.get(f"{r['kind']}:{r['device']}") != r["key"]]
    if not due:
        return []
    for r in due:
        told[f"{r['kind']}:{r['device']}"] = r["key"]
    monitor.save_state(MONITOR_STATE, state)
    for r in due:
        log(f"alert {r['title']}")
        if do_notify:
            notify(r["title"], r["message"])
        if do_email:
            send_email(r["title"], r["message"])
    return due


def api_battery(device):
    """One device's summary, log and full level history (GET /api/battery)."""
    import battery
    log = [r for r in battery.load_log(BATTERY_LOG) if r["Device"] == device]
    hist = [h for h in battery.load_history(BATTERY_HISTORY) if h["Device"] == device]
    summary = battery.summarize([device], log, hist, battery_levels())
    # typed-in levels belong on the chart too (By: manual)
    hist = sorted(hist + battery.manual_points(log), key=lambda h: h["Time"])
    if summary:
        import monitor
        mon = next((m for m in monitor.load(MONITORS_CSV) if m["Device"] == device), None)
        summary[0].update(battery_status(device, mon, monitor.load_state(MONITOR_STATE)))
    return {"summary": summary[0] if summary else None,
            "log": sorted(log, key=lambda r: (r["Date"], r["Updated"]), reverse=True),
            "history": hist}


def battery_write(action, req):
    """add / edit / delete one battery_log.csv entry from a request dict
    (the API's and the CLI's shared path). Returns the entry, or raises
    ValueError / KeyError."""
    import battery
    rows = battery.load_log(BATTERY_LOG, include_deleted=True)
    pick = lambda *ks: {k.capitalize(): req[k] for k in ks if k in req}  # noqa: E731
    if action == "add":
        f = pick("device", "event", "date", "battery", "level", "notes")
        e = battery.add_entry(rows, f.get("Device", ""), f.get("Event", "replaced"),
                              f.get("Date", ""), f.get("Battery", ""), f.get("Level", ""),
                              f.get("Notes", ""))
    elif action == "edit":
        e = battery.edit_entry(rows, str(req.get("id", "")),
                               pick("device", "event", "date", "battery", "level", "notes"))
        if e is None:
            raise KeyError("unknown battery log entry")
    else:
        if not battery.delete_entry(rows, str(req.get("id", ""))):
            raise KeyError("unknown battery log entry")
        e = {"Id": str(req.get("id", ""))}
    battery.save_log(BATTERY_LOG, rows)
    return e


def cmd_battery(args):
    act = args.action
    if act in ("log", "edit", "delete"):
        req = {k: v for k, v in (("device", args.device), ("event", args.event),
                                 ("date", args.date), ("battery", args.type),
                                 ("level", args.level), ("notes", args.note),
                                 ("id", args.id)) if v is not None}
        if act == "log" and not args.device:
            sys.exit('  usage: netinv battery log "Device" [--type "2x AA"] [--note ...]')
        if act != "log" and not args.id:
            sys.exit(f"  usage: netinv battery {act} --id <entry id>   (ids: netinv battery history)")
        try:
            e = battery_write({"log": "add"}.get(act, act), req)
        except (ValueError, KeyError) as err:
            sys.exit(f"  ! {err}")
        print(f"  {act}: {e['Id']}" + (f"  {e['Date']} {e['Device']}: {e['Event']}"
                                      f"{' (' + e['Battery'] + ')' if e['Battery'] else ''}"
                                      if act != "delete" else " deleted"))
        return
    if act == "backfill":
        battery_backfill(args.days, dry_run=args.dry_run)
        return
    if act == "history":
        if not args.device:
            sys.exit('  usage: netinv battery history "Device"')
        d = api_battery(args.device)
        s = d["summary"] or {}
        lvl = f"{s['pct']}%" if s.get("pct") is not None else "unknown"
        print(f"  {args.device}: level {lvl} · battery {s.get('battery') or '-'} · "
              f"last changed {s.get('last_changed') or '-'}"
              + (f" · every ~{s['avg_days']} days, next ~{s['next_due']}" if s.get("avg_days") else ""))
        for e in d["log"]:
            print(f"    {e['Date']}  {e['Event']:8} {e['Battery'][:18]:18} "
                  f"{(e['Level'] + '%') if e['Level'] else '':5} {e['Notes'][:50]:50} "
                  f"[{e['Source']} {e['Id']}]")
        for h in d["history"][-15:]:
            print(f"    {h['Time'].replace('T', ' ')}  level {h['Level']} ({h['Provider']})")
        return
    data = api_batteries()
    print(f"  {'Device':32} {'Level':>6}  {'Battery':16} {'Changed':10} {'Days':>5} {'Every':>6}  Next")
    for s in data["devices"]:
        lvl = f"{s['pct']}%" if s["pct"] is not None else "?"
        print(f"  {s['device'][:32]:32} {lvl:>6}  {s['battery'][:16]:16} "
              f"{s['last_changed'] or '-':10} {s['days_since'] if s['days_since'] is not None else '-':>5} "
              f"{(str(s['avg_days']) + 'd') if s['avg_days'] else '-':>6}  {s['next_due'] or '-'}")
    print("\n  log a change: netinv battery log \"<device>\" --type \"2x AA\" --note \"...\"")


def alert_place(device, mon, master, home_rows):
    """(name, room) an alert shows for a monitored device. One with no network
    row is monitored by its cloud's name ('Motion Sensor'): home.csv knows it
    as 'Entry Motion Sensor', in the Entry. A network device keeps its own."""
    import home
    import monitor
    h = find_home_row(device, mon, "", master, home_rows)[0] or {}
    own = monitor.norm(h.get("Device", "")) == monitor.norm(device)
    room = h.get("Room", "")
    return (device if own else h.get("Name") or device), ("" if room == home.TODO else room)


def deliver_monitor_alerts(alerts, master, home_rows, do_email, do_notify, pending=()):
    """Print, log to events.csv, and optionally notify / email monitor alerts.
    pending: [device, kind, message, time] from passes whose email failed;
    they go in this email too. Returns the alerts still not emailed (with
    their times) when the email fails, else []."""
    import monitor
    mons = {m["Device"]: m for m in monitor.load(MONITORS_CSV)}
    # events.csv and the queue keep the monitor's own name: it's their key
    place = lambda dev: alert_place(dev, mons.get(dev), master, home_rows)  # noqa: E731
    stamp = now_stamp()
    queue = [list(p) for p in pending if len(p) == 4 and p[1] in MONITOR_WORD]
    for dev, kind, msg in alerts:
        log(f"alert {dev}: {msg}")
        rows = monitor.rows_for({"Device": dev}, master)
        r = dict(rows[0]) if rows else {k: "" for k in FIELDS}
        r["Device"], r["Source"] = dev, f"monitor: {msg}"
        log_events([r], kind=kind)
        if do_notify:
            notify(f"{place(dev)[0]}: {MONITOR_WORD[kind].lower()}", msg)
        queue.append([dev, kind, msg, stamp])
    if not do_email or not queue:
        return []
    if not email_settings().get("to"):
        warn("alerts not emailed: email isn't set up (netinv set-email)")
        return []
    lines = [f"Device alerts at {stamp}", ""]
    counts = {}
    for dev, kind, msg, at in queue:
        counts[kind] = counts.get(kind, 0) + 1
        rows = monitor.rows_for({"Device": dev}, master)
        r = rows[0] if rows else {}
        late = f"   (raised {at.replace('T', ' ')}; not delivered then)" if at != stamp else ""
        name, room = place(dev)
        lines += [f"{MONITOR_WORD[kind]}: {name}{late}", f"  {msg}",
                  f"  Room: {room or '-'}   IP: {r.get('IP') or '-'}   "
                  f"MAC: {r.get('MAC') or '-'}", ""]
    subject = (f"netinventory: {place(queue[0][0])[0]} {queue[0][2]}" if len(queue) == 1 else
               "netinventory: " + ", ".join(f"{n} {MONITOR_WORD[k].lower()}"
                                            for k, n in counts.items()))
    ok, msg = send_email(subject, "\n".join(lines))
    if ok:
        log(f"email: {msg}")
        return []
    error(f"alert email failed, {len(queue)} alert(s) kept for the next pass: {msg}")
    return queue


def _redact(text, spec):
    """text without the sync target's user@host, host or path."""
    host = spec.split(":", 1)[0]
    for s in sorted({spec, host, host.split("@")[-1], *spec.split(":", 1)[1:]} - {""},
                    key=len, reverse=True):
        text = text.replace(s, "the other copy")
    return text[:200]


_SYNCING = threading.Lock()              # one sync at a time in this process


def start_sync(spec):
    """run_sync beside the scanning, which it would hold up for a minute or
    two when the other copy's connection is slow. False, and nothing started,
    while the last one is still at it."""
    if _SYNCING.locked():
        return False
    threading.Thread(target=run_sync, args=(spec,), daemon=True, name="sync").start()
    return True


def run_sync(spec, dry_run=False, scanner=None):
    """Sync with another copy; a failure is printed, never raised, so a
    Pi that's down can't stop the watch. Waits for one that is running.
    Returns the changed files or None."""
    with _SYNCING:
        return _run_sync(spec, dry_run, scanner)


def _run_sync(spec, dry_run, scanner):
    import sync
    began = time.monotonic()
    for attempt in range(3):
        try:
            changed = sync.sync(DATA_DIR, sync.target(spec, SYNC_KEY), dry_run=dry_run,
                                log=lambda m: (logs.problem if "skipped" in m else logs.note)(m.strip()),
                                scanner=SYNC_SCANNER if scanner is None else scanner)
            break
        except sync.Conflict as e:       # an edit landed mid-sync; merge again
            if attempt == 2:
                warn(f"sync with {spec}: {e} kept changing; trying again next time")
                return None
        except Exception as e:  # noqa: BLE001
            error(f"sync with {spec}: {e}")
            if not dry_run:
                # source_health.json goes to every copy and its viewers: the
                # reason, never the target's user, address or path
                source_ok("sync", False, message=_redact(str(e), spec))
            return None
    if not dry_run:
        source_ok("sync", True, count=len(changed or ()),
                  message=f"{len(changed)} file(s) merged" if changed else "in step")
    if dry_run:
        log(f"sync with {spec} (dry run, nothing written): "
            + (f"{len(changed)} file(s) would merge" if changed else "in step"))
    else:
        log(f"sync with {spec}: "
            + (f"{len(changed)} file(s) merged ({', '.join(sorted(changed))})" if changed else "in step")
            + f", {time.monotonic() - began:.0f} s")
    return changed


def cmd_sync(args):
    if args.action == "export":
        import sync
        json.dump(sync.export_dir(DATA_DIR), sys.stdout)
        return
    if args.action == "import":
        import sync
        data = json.load(sys.stdin)
        if isinstance(data, dict) and data.get(sync.GUARDED):
            # only if nothing changed here since the export it merged from
            try:
                sync.agent_import(DATA_DIR, data.get("files"), data.get("expect"))
            except sync.Conflict as e:
                print(f"CONFLICT: {e}", file=sys.stderr)
                sys.exit(3)
            return
        sync.import_dir(DATA_DIR, {k: v for k, v in data.items()})   # an older copy's
        return
    spec = args.target or SYNC_TARGET
    if not spec:
        sys.exit("  usage: netinv sync user@host[:path]   (or set sync_target in ~/.netinv/config)")
    if run_sync(spec, dry_run=args.dry_run, scanner=args.scanner or None) is None:
        sys.exit(1)


def agent_token():
    """The shared secret between the agent (the Pi) and the server copy."""
    import connectors
    return connectors.kc_get("agent", "token") or ""


def cmd_agent_token(args):
    """Show whether an agent token is set (never the token), or --generate one.
    Copy it to the other side with creds-export --only agent | creds-import."""
    import connectors
    import secrets
    if args.generate:
        connectors.kc_set("agent", "token", secrets.token_urlsafe(32))
    t = agent_token()
    if not t:
        sys.exit("  no agent token: netinv agent-token --generate")
    print(f"  agent token set (sha256 {hashlib.sha256(t.encode()).hexdigest()[:12]}…)"
          " — compare this on both copies")


def cmd_agent(args):
    """Keep this copy and a server copy in step over one outbound HTTPS
    connection (the poolhound pattern): hold GET /api/agent/stream open, sync
    when the server says something changed, and every AGENT_EVERY regardless.
    This copy's scan data, levels and events replace the server's (it doesn't
    scan); edits merge both ways (sync.py). Prints only changes and errors."""
    logs.service()
    import sync
    import monitor
    try:
        tgt = sync.HttpTarget(args.url or AGENT_URL, agent_token())
    except ValueError as e:
        sys.exit(f"  ! {e}")
    url = tgt.url
    every = monitor.parse_duration(args.every or AGENT_EVERY) or 300
    last_err = [""]

    def say_err(msg):
        if msg != last_err[0]:          # once per distinct error, not per retry
            warn(msg)
            last_err[0] = msg

    def run():
        for _ in range(3):              # a conflict means the server changed mid-sync
            try:
                changed = sync.sync(DATA_DIR, tgt, log=lambda m: None, scanner=True)
            except sync.Conflict:
                continue
            except Exception as e:  # noqa: BLE001
                say_err(f"sync with {url}: {e}")
                return False
            if last_err[0]:
                log("sync working again")
                last_err[0] = ""
            if changed:
                log("synced: " + ", ".join(
                    f"{n} ({'here' if m else ''}{' and ' if m and t else ''}{'server' if t else ''})"
                    for n, (m, t) in sorted(changed.items())))
            return True
        say_err(f"sync with {url}: kept changing; trying again later")
        return False

    if args.once:
        sys.exit(0 if run() else 1)
    last, backoff = 0.0, 5
    backed_up = [None]
    while True:
        if time.time() - last >= every:
            run()
            last = time.time()
            if backed_up[0] != dt.date.today():
                backed_up[0] = dt.date.today()
                # not recorded in source_health.json: the scanner's copy of
                # that file replaces this one at the next sync
                backup_pass(record=False)
        try:
            req = urllib.request.Request(url + "/api/agent/stream", headers={
                "Authorization": "Bearer " + tgt.token, "Accept": "text/event-stream",
                "User-Agent": "netinv-agent"})
            # the server pings every 25s, so 90s of silence means a dead link
            with sync.agent_opener().open(req, timeout=90) as r:
                backoff = 5
                for line in r:
                    if line.startswith(b"event: sync") or time.time() - last >= every:
                        run()
                        last = time.time()
        except Exception as e:  # noqa: BLE001
            say_err(f"stream {url}: {e}")
            time.sleep(backoff)
            backoff = min(backoff * 2, 300)


# Login tokens cached outside the credential store, copied along with it.
# (the login tokens: connectors.token_path, named connectors.TOKEN_NAMES in transit)


def cmd_creds(args):
    """creds-export: every stored credential (and cached login tokens) as
    JSON on stdout, for `deploy.sh --copy-credentials` to pipe over ssh;
    creds-import: store that JSON here. Never written to a file in transit."""
    import connectors
    providers = dict(connectors.PROVIDERS, email=EMAIL_FIELDS + EMAIL_OPTIONAL,
                     agent=[("token", True, "")], gateway=GATEWAY_FIELDS)
    if args.action == "export":
        if sys.stdout.isatty():
            sys.exit("  refusing to print secrets to a terminal; pipe it (deploy.sh does)")
        out = {"creds": {}, "tokens": {}}
        only = {p.strip() for p in (getattr(args, "only", "") or "").split(",") if p.strip()}
        if only - set(providers):
            sys.exit(f"  ! unknown provider(s): {', '.join(sorted(only - set(providers)))}")
        for p, fields in providers.items():
            if only and p not in only:
                continue
            got = {f: v for f, *_ in fields if (v := connectors.kc_get(p, f))}
            if got:
                out["creds"][p] = got
        for prov, name in connectors.TOKEN_NAMES.items():
            path = connectors.token_path(prov)
            if os.path.exists(path) and not only:
                with open(path) as f:
                    out["tokens"][name] = f.read()
        json.dump(out, sys.stdout)
        return
    data = json.load(sys.stdin)
    n = 0
    for p, fields in (data.get("creds") or {}).items():
        if p not in providers:
            continue
        if p == "gateway" and _gateway_in_keychain():
            store_router_creds(fields.get("user") or "admin", fields.get("password") or "")
            n += len(fields)
            continue
        names = {f for f, *_ in providers[p]}
        for f, v in fields.items():
            if f in names:
                connectors.kc_set(p, f, v)
                n += 1
    by_name = {name: prov for prov, name in connectors.TOKEN_NAMES.items()}
    for name, text in (data.get("tokens") or {}).items():
        if name in by_name and isinstance(text, str):
            connectors.save_token(by_name[name], text)
    print(f"  stored {n} credential field(s) and {len(data.get('tokens') or {})} login token(s)")


def heartbeat():
    """GET HEARTBEAT_URL (if set) so an outside service notices when this
    Mac, its network, or the watch stops: the one failure it can't report
    itself. A failed ping never stops the watch."""
    if not HEARTBEAT_URL:
        return
    try:
        urllib.request.urlopen(HEARTBEAT_URL, timeout=10).close()
    except Exception as e:  # noqa: BLE001
        warn(f"heartbeat: {e}")


def local_macs():
    """MACs of this machine's own interfaces: it can't report itself offline."""
    try:
        out = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=5).stdout
    except Exception:  # noqa: BLE001
        return set()
    return {norm_mac(m) for m in re.findall(r"ether ([0-9a-f:]{17})", out)}


def cmd_monitor(args):
    import monitor
    mons = monitor.load(MONITORS_CSV)
    act = args.action
    if act in ("on", "off"):
        if not args.device:
            sys.exit(f"  usage: netinv monitor {act} \"Device name\"")
        master = load_master()
        key = monitor.norm(args.device)
        m = next((x for x in mons if monitor.norm(x["Device"]) == key), None)
        if m is None and act == "off":
            sys.exit(f"  '{args.device}' is not in {MONITORS_CSV}")
        if m is None:
            rows = monitor.rows_for({"Device": args.device}, master)
            name = rows[0]["Device"] if rows and rows[0]["Device"] else args.device
            m = {k: "" for k in monitor.FIELDS}
            m["Device"] = name
            m["OfflineAfter"] = "" if args.battery and not args.offline else "1h"
            mons.append(m)
            if not rows:
                print(f"  note: '{args.device}' is not in devices.csv; it will be matched "
                      f"to a cloud battery reading by name (or set --match provider=name)")
        m["Enabled"] = "yes" if act == "on" else "no"
        for field, val in (("OfflineAfter", args.offline), ("BatteryBelow", args.battery),
                           ("Check", args.check), ("Match", args.match)):
            if val is not None:
                m[field] = "" if val in ("off", "-") else str(val)
        bad = monitor.validate(m)
        if bad:
            sys.exit("  " + "; ".join(bad))
        monitor.save(MONITORS_CSV, mons)
        print(f"  {m['Device']}: {'on' if act == 'on' else 'off'}  "
              f"offline after {m['OfflineAfter'] or '-'}, battery below "
              f"{(m['BatteryBelow'] + '%') if m['BatteryBelow'] else '-'}, "
              f"check {m['Check'] or 'auto'}")
        return
    if act == "check":
        alerts = monitor_pass(load_master(), None, do_email=args.email, do_notify=args.notify,
                              cloud="now" if args.cloud_now else "skip" if args.no_cloud else "auto")
        heartbeat()
        if not alerts:
            print("  monitors: nothing new to report")
        if not args.quiet:
            _print_monitors(monitor.load(MONITORS_CSV))
        return
    if act == "batteries":
        import connectors
        # online-only Home Assistant devices carry no battery: not listed here
        readings = [r for r in connectors.batteries(report=source_ok) if not r.get("presence")]
        for rd in sorted(readings, key=lambda r: (r["pct"] if r["pct"] is not None else 999)):
            pct = f"{rd['pct']}%" if rd["pct"] is not None else "?"
            print(f"  {pct:>5}  {rd['provider']:6} {rd['name'][:34]:34} {str(rd['level'])[:8]:8} "
                  f"{'online' if rd['online'] else 'OFFLINE' if rd['online'] is False else '':7} "
                  f"{rd['model'][:24]}")
        print(f"\n  {len(readings)} reading(s). Watch one: netinv monitor on \"<name>\" --battery 20")
        return
    if act == "suggest":
        import connectors
        import home
        master = load_master()
        print("  asking the clouds for battery levels…")
        rows = monitor.suggest(master, [r for r in connectors.batteries(report=source_ok)
                                        if not r.get("presence")], mons,
                               home.load_home(HOME_CSV), local_macs())
        if not rows:
            print("  nothing new to suggest")
            return
        for m, why in rows:
            print(f"  + {m['Device'][:34]:34} offline>{m['OfflineAfter'] or '-':4} "
                  f"battery<={m['BatteryBelow'] or '-':3} check={m['Check'] or 'auto':6}  ({why})")
        if args.apply:
            monitor.save(MONITORS_CSV, mons + [m for m, _ in rows])
            print(f"\n  added {len(rows)} monitor(s) to {MONITORS_CSV}; "
                  f"turn any off with: netinv monitor off \"<name>\"")
        else:
            print(f"\n  {len(rows)} suggestion(s). Re-run with --apply to add them "
                  f"(then edit {os.path.basename(MONITORS_CSV)} or use monitor on/off)")
        return
    _print_monitors(mons)


def _print_monitors(mons):
    import monitor
    if not mons:
        print("  no monitors yet. Start with: netinv monitor suggest   "
              "or: netinv monitor on \"QNAP NAS\" --offline 30m")
        return
    state = monitor.load_state(MONITOR_STATE)
    master = load_master()
    now = dt.datetime.now()
    print(f"  {'':3} {'Device':34} {'Offline>':8} {'Batt<=':6} {'Check':8} Status")
    for m in mons:
        rows = monitor.rows_for(m, master)
        print(f"  {'on ' if monitor.enabled(m) else 'off'} {m['Device'][:34]:34} "
              f"{m['OfflineAfter'] or '-':8} {(m['BatteryBelow'] + '%') if m['BatteryBelow'] else '-':6} "
              f"{monitor.check_of(m, rows):8} {monitor.status_line(state.get(m['Device'], {}), now)}")
        for problem in monitor.validate(m):
            print(f"      ! {problem}")
    print(f"\n  edit {MONITORS_CSV}, or: netinv monitor on|off \"<name>\" "
          f"[--offline 2h] [--battery 20] [--check tcp:443]")


def api_monitors():
    """Monitors with their live state, for GET /api/monitors."""
    import monitor
    state = monitor.load_state(MONITOR_STATE)
    master = load_master()
    now = dt.datetime.now()
    out = []
    for m in monitor.load(MONITORS_CSV):
        st = state.get(m["Device"], {})
        out.append({**m, "enabled": monitor.enabled(m),
                    "check": monitor.check_of(m, monitor.rows_for(m, master)),
                    "up": st.get("up"), "last_ok": st.get("last_ok", ""),
                    "battery": st.get("battery"), "status": monitor.status_line(st, now),
                    "alerting": bool(st.get("offline_alerted") or st.get("battery_alerted"))})
    return out


def cmd_wifi_scan(args):
    """Classify a pasted/exported Wi-Fi survey as mine vs neighbor."""
    src = args.file
    text = sys.stdin.read() if src in (None, "-") else open(src).read()
    items = classify_scan(parse_wifi_scan(text), load_master())
    if not items:
        print("  no BSSIDs parsed (paste the survey table, or pass a file)")
        return
    mine = [i for i in items if i["verdict"] == "MINE"]
    print(f"  parsed {len(items)} APs · {len(mine)} mine · {len(items)-len(mine)} neighbor"
          f"  (home SSIDs: {', '.join(sorted(home_ssids())) or 'none set'})\n")
    print(f"  {'BAND':7} {'CH':3} {'BSSID':18} {'RSSI':5} {'VERDICT':8} {'SSID / why'}")
    for i in sorted(items, key=lambda x: (x["verdict"] != "MINE", -(x["rssi"] or -999))):
        why = i["why"] or i["ssid"] or "(hidden)"
        print(f"  {i['band']:7} {i['chan']:3} {i['bssid']:18} "
              f"{(str(i['rssi'])+'dBm') if i['rssi'] is not None else '':5} "
              f"{i['verdict']:8} {why}")
    with open(WIFI_SCAN_OUT, "w", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["Band", "Channel", "BSSID", "SSID", "RSSI", "Verdict", "Why", "MatchMAC"])
        for i in items:
            w.writerow([i["band"], i["chan"], i["bssid"], i["ssid"], i["rssi"],
                        i["verdict"], i["why"], i["match"]])
    print(f"\n  wrote {WIFI_SCAN_OUT}")

    if args.add_mine:
        master = load_master()
        added = 0
        for i in mine:
            if i["bssid"] in master:
                continue
            row = {k: "" for k in FIELDS}
            row.update({"MAC": i["bssid"], "Vendor": "", "Source": "wifi-scan",
                        "LastSeen": dt.date.today().isoformat(), "Link": "Wi-Fi",
                        "Notes": f"Wi-Fi radio seen in scan ({i['ssid'] or 'hidden'})"})
            if i["match"]:
                row["Device"] = master[i["match"]]["Device"]
                row["Hostname"] = master[i["match"]]["Hostname"]
            elif i["why"].startswith("your SSID"):
                row["Device"] = f"Wi-Fi AP ({i['ssid']})"
            row["Status"] = "offline"
            master[i["bssid"]] = row
            added += 1
        save_master(master)
        write_reports(master)
        print(f"  added {added} of-mine BSSID(s) to inventory")


# --------------------------------------------------------------------------- #
# active fingerprinting (ports + service banners -> device-type guess)
# --------------------------------------------------------------------------- #
# port -> (service hint, device-type hint)
_PORT_HINTS = {
    554: ("RTSP", "IP camera"), 8554: ("RTSP", "IP camera"),
    8060: ("Roku ECP", "Roku / TV"), 8008: ("Google Cast", "Chromecast / Nest"),
    8009: ("Google Cast", "Chromecast / Nest"), 9999: ("TP-Link Kasa", "Kasa plug/switch"),
    6668: ("Tuya", "Tuya/SmartLife device"), 1883: ("MQTT", "IoT hub/broker"),
    8883: ("MQTT/TLS", "IoT hub/broker"), 5000: ("UPnP/AirPlay", "media/NAS"),
    7000: ("AirPlay", "Apple TV/HomePod"), 3689: ("DAAP", "Apple media"),
    631: ("IPP", "printer"), 9100: ("JetDirect", "printer"), 515: ("LPD", "printer"),
    32400: ("Plex", "media server"), 5353: ("mDNS", ""), 1900: ("SSDP", ""),
    22: ("SSH", "computer/server"), 3306: ("MySQL", "server"), 445: ("SMB", "computer/NAS"),
    62078: ("iOS-sync", "iPhone/iPad"), 49152: ("UPnP", "media/IoT"),
}


def fingerprint_host(ip, fast=True):
    """nmap service scan over a curated IoT port set + HTTP banner grab."""
    ports = "21,22,23,80,443,445,515,554,631,1883,3306,3689,5000,7000,8000,"\
            "8008,8009,8060,8080,8443,8554,8883,9100,9999,32400,49152,62078"
    info = {"ports": [], "services": [], "http": ""}
    try:
        out = subprocess.run(
            ["nmap", "-Pn", "-n", "-T4", "--open", "-p", ports]
            + (["-sV", "--version-light"] if not fast else []) + [ip],
            capture_output=True, text=True, timeout=120).stdout
    except Exception as e:  # noqa: BLE001
        info["error"] = str(e)
        return info
    for line in out.splitlines():
        m = re.match(r"\s*(\d+)/tcp\s+open\s+(\S+)\s*(.*)$", line)
        if not m:
            continue
        port = int(m.group(1))
        info["ports"].append(port)
        name, extra = m.group(2).strip(), m.group(3).strip()
        svc = f"{name} {extra}".strip()
        if svc and svc != "unknown":
            info["services"].append(f"{port}:{svc}")
    # HTTP banner (Server header + <title>)
    for port, scheme in ((80, "http"), (8080, "http"), (443, "https"), (8008, "http")):
        if port in info["ports"]:
            try:
                r = subprocess.run(
                    ["curl", "-sk", "-m", "4", "-D", "-", f"{scheme}://{ip}:{port}/"],
                    capture_output=True, text=True, timeout=6).stdout
                srv = re.search(r"^Server:\s*(.+)$", r, re.M | re.I)
                ttl = re.search(r"<title>([^<]{1,60})</title>", r, re.I)
                bits = [b.group(1).strip() for b in (srv, ttl) if b]
                if bits:
                    info["http"] = " | ".join(bits)
                    break
            except Exception:  # noqa: BLE001
                pass
    return info


def guess_type(vendor, info):
    """Heuristic device-type label from vendor + open ports + service/HTTP banners."""
    types, ports = [], set(info.get("ports", []))
    for p in ports:
        hint = _PORT_HINTS.get(p, ("", ""))[1]
        if hint:
            types.append(hint)
    blob = (vendor + " " + info.get("http", "") + " "
            + " ".join(info.get("services", []))).lower()
    for kw, t in (("broadband|gateway|router|openwrt|technicolor|vantiva", "router/gateway"),
                  ("iphone-sync", "iPhone/iPad"), ("roku|dial", "Roku / TV"),
                  ("hue|hap", "Hue / HomeKit"), ("epson|ipp|jetdirect|printer", "printer"),
                  ("dahua|hikvision|raysharp|rtsp|camera", "IP camera"),
                  ("synology|qnap|smb|netbios", "NAS / computer"),
                  ("sonos|airplay|spotify", "speaker / media"),
                  ("plex", "media server"), ("mqtt", "IoT hub"),
                  ("espressif|tuya|tasmota|smartlife", "ESP/smart-home device")):
        if re.search(kw, blob):
            types.append(t)
    # de-dup preserving order
    seen, out = set(), []
    for t in types:
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return ", ".join(out[:3])


def fingerprint_rows(rows, fast=False, apply_notes=False, verbose=True):
    """Fingerprint each row; optionally record findings to Notes. Returns
    [(row, info, guess)]. Notes are only set when there's a real signal, and
    they're prefixed 'fp:' so a later run can skip already-fingerprinted rows."""
    results = []
    for r in rows:
        if not r["IP"]:
            continue
        info = fingerprint_host(r["IP"], fast=fast)
        g = guess_type(r["Vendor"], info)
        results.append((r, info, g))
        if verbose:
            print(f"  {r['IP']:15} {r['MAC']}  {r['Vendor'][:22] or '?':22}")
            if info.get("ports"):
                print(f"      ports: {','.join(str(p) for p in sorted(info['ports']))}")
            if info.get("services"):
                print(f"      svc:   {'; '.join(info['services'][:5])}")
            if info.get("http"):
                print(f"      http:  {info['http']}")
            print(f"      ==> guess: {g or '(unclear — vendor only)'}\n")
        if apply_notes:
            parts = [f"fp: {r['Vendor'] or '?'}"]
            if g:
                parts.append(g)
            if info.get("ports"):
                parts.append("ports " + ",".join(str(p) for p in sorted(info["ports"])))
            # Keep anything a person wrote; replace only an earlier fp: finding.
            own = r["Notes"].split(" | fp:")[0] if not r["Notes"].startswith("fp:") else ""
            r["Notes"] = " | ".join(x for x in (own.strip(), "; ".join(parts)) if x)
    return results


def cmd_fingerprint(args):
    master = load_master()
    enrich_vendors(master)
    if args.target:
        t = norm_mac(args.target) if ":" in args.target and len(args.target) == 17 else args.target
        rows = [r for r in master.values() if r["MAC"] == t or r["IP"] == args.target]
    else:
        rows = [r for r in master.values()
                if not r["Device"] and r["Status"] == "online" and r["IP"]][:args.limit]
    if not rows:
        print("  nothing to fingerprint (give an IP/MAC, or run a scan first)")
        return
    print(f"  fingerprinting {len(rows)} device(s) — this runs active nmap scans\n")
    fingerprint_rows(rows, fast=args.fast, apply_notes=args.apply)
    if args.apply:
        save_master(master)
        write_reports(master)
        print("  wrote fingerprint hints to Notes")


def pair_suggestions(master, by_mac=False):
    """MAC groups that look like one device (a wired + Wi-Fi box, a phone on a
    new private address), each with a suggested shared name and a confidence:
    [{method, confidence, host, names, name, rows}]. Used by `pairs` and
    /api/pairs."""
    groups = [("hostname", g) for g in suggest_pairs(master)]
    if by_mac:
        seen = {frozenset(r["MAC"] for r in g) for _, g in groups}
        for g in suggest_pairs_by_mac(master):
            if frozenset(r["MAC"] for r in g) not in seen:
                groups.append(("mac-seq", g))
    out = []
    for method, grp in groups:
        host = next((r["Hostname"] for r in grp if r["Hostname"]), "")
        names = sorted({r["Device"] for r in grp if r["Device"]})
        suggested = names[0] or host if names else host
        suggested = suggested or grp[0]["Hostname"] or grp[0]["MAC"]
        links = sorted({link_class(r["Link"]) for r in grp if link_class(r["Link"])})
        conf = "strong" if len(links) > 1 else ("ok" if method == "hostname" else "weak")
        out.append({"method": method, "confidence": conf, "host": host,
                    "names": names, "name": suggested, "rows": grp})
    return out


def settle_carried(mac, action):
    """Confirm or undo a name carry_names gave a new private address.
    Returns (HTTP code, JSON body)."""
    if action not in ("confirm", "undo"):
        return 400, {"error": "action must be confirm or undo"}
    master = load_master()
    row = master.get(norm_mac(mac or ""))
    if row is None or CARRIED_NOTE not in (row.get("Notes") or ""):
        return 404, {"error": "no carried name on that MAC"}
    row["Notes"] = re.sub(re.escape(CARRIED_NOTE) + r" \S+ \(same network name\); confirm ?",
                          "", row["Notes"]).strip()
    if action == "undo":
        row["Device"] = ""
    save_master(master)
    write_reports(master)
    return 200, {"ok": True, "mac": row["MAC"], "name": row["Device"]}


def pair_key(macs):
    """One key per MAC group, whatever the order or spelling."""
    return ",".join(sorted(norm_mac(m) for m in macs))


def dismissed_pairs():
    import store
    return {r["Key"] for r in store.read_rows(PAIRS_DISMISSED, ("Key", "When"))}


def dismiss_pair(macs):
    """Remember that these MACs are not one device. (code, body)."""
    import store
    if not isinstance(macs, list) or not 2 <= len(macs) <= 8 or not all(
            isinstance(m, str) and norm_mac(m).count(":") == 5 for m in macs):
        return 400, {"error": "macs: 2-8 MAC addresses"}
    rows = store.read_rows(PAIRS_DISMISSED, ("Key", "When"))
    key = pair_key(macs)
    if key not in {r["Key"] for r in rows}:
        rows.append({"Key": key, "When": now_stamp()})
        store.write_rows(PAIRS_DISMISSED, ("Key", "When"), rows)
    return 200, {"ok": True, "key": key}


def api_pairs(master):
    """GET /api/pairs: likely same-device MAC groups for the Devices page,
    then names carry_names gave new private addresses (kind 'carried'),
    which want confirming. Groups dismissed as "not the same" are left out."""
    gone = dismissed_pairs()
    carried = [{"kind": "carried", "name": r["Device"], "macs": [r["MAC"]],
                "host": r["Hostname"], "confidence": "unconfirmed",
                "from": (re.search(re.escape(CARRIED_NOTE) + r" (\S+)", r["Notes"]) or ["", ""])[1],
                "rows": [{"MAC": r["MAC"], "IP": r["IP"], "link": link_class(r["Link"]),
                          "Vendor": r["Vendor"], "Device": r["Device"],
                          "Hostname": r["Hostname"], "Status": r["Status"]}]}
               for r in master.values() if CARRIED_NOTE in (r.get("Notes") or "")]
    return carried + [{"name": p["name"], "confidence": p["confidence"], "host": p["host"],
             "macs": [r["MAC"] for r in p["rows"]],
             "rows": [{"MAC": r["MAC"], "IP": r["IP"], "link": link_class(r["Link"]),
                       "Vendor": r["Vendor"], "Device": r["Device"],
                       "Hostname": r["Hostname"], "Status": r["Status"]} for r in p["rows"]]}
            for p in pair_suggestions(master)
            if pair_key([r["MAC"] for r in p["rows"]]) not in gone]


def cmd_pairs(args):
    """Show (or apply) suggested same-device MAC groupings."""
    master = load_master()
    groups = pair_suggestions(master, args.by_mac)
    if not groups:
        print("  no multi-MAC devices detected"
              + ("" if args.by_mac else " by shared hostname (try --by-mac)"))
        return

    applied = 0
    for p in groups:
        method, conf, host, names = p["method"], p["confidence"], p["host"], p["names"]
        grp, suggested = p["rows"], p["name"]
        print(f"\n  [{method}/{conf}] {host or grp[0]['Vendor']}"
              + (f"  (named: {', '.join(names)})" if names else ""))
        for r in grp:
            print(f"    {r['MAC']}  {r['IP']:15} {link_class(r['Link']) or '—':9} "
                  f"{r['Vendor'][:22]:22} {r['Device'] or '(unnamed)'}")
        macs = " ".join(r["MAC"] for r in grp)
        if args.apply:
            for r in grp:
                r["Device"] = suggested
            applied += 1
            print(f"    -> named all as '{suggested}'")
        else:
            print(f'    ./netinv.py name "{suggested}" {macs}')
    if args.apply:
        save_master(master)
        write_reports(master)
        print(f"\n  applied {applied} grouping(s)")


MAX_NAME_LEN = 64


def apply_name(master, macs, device, *, create=True):
    """Assign a friendly Device name to one or more MACs. Pure over `master`
    (mutates it, returns the count changed). `device` is trimmed/capped; an
    empty string clears the name. When create is False, unknown MACs are
    skipped (used by the API, which only renames devices it already knows)."""
    device = (device or "").strip()[:MAX_NAME_LEN]
    changed = 0
    for raw in macs:
        mac = norm_mac(raw)
        if mac.count(":") != 5:
            continue
        if mac not in master:
            if not create:
                continue
            master[mac] = {k: "" for k in FIELDS}
            master[mac]["MAC"] = mac
            master[mac]["Source"] = "manual"
        master[mac]["Device"] = device
        changed += 1
    return changed


def cmd_name(args):
    master = load_master()
    olds = [master[m]["Device"] for m in map(norm_mac, args.macs) if m in master]
    changed = apply_name(master, args.macs, args.device)
    save_master(master)
    names_follow(master, olds, (args.device or "").strip()[:MAX_NAME_LEN])
    write_reports(master)
    print(f"  set Device='{args.device}' on {changed} MAC(s)")


def cmd_home(args):
    import home
    master = load_master()
    rooms = home.load_rooms(ROOMS_CSV)
    rows = home.load_home(HOME_CSV)
    if args.action == "rooms":
        import connectors
        if args.source != "tuya":
            print(f"  {args.source} has no rooms to import; rooms come from tuya")
            sys.exit(1)
        c = connectors.creds(args.source)
        if not c:
            print(f"  {args.source} is not configured; run: netinv set-cloud {args.source}")
            sys.exit(1)
        app = connectors.tuya_rooms(c)
        if not rooms:
            rooms = home.starter_rooms()
        added = home.merge_rooms(rooms, app)
        home.write_csv(ROOMS_CSV, home.ROOM_FIELDS, rooms)
        # Keep netinventory's name for a device already linked (it may have
        # been renamed on the board but not pushed yet); new ones take the app's.
        known = {a["Id"]: a["Device"] for a in home.load_app_rooms(APP_ROOMS_CSV) if a["Id"]}
        links = [{"App": args.source, "Device": known.get(i, d.strip()),
                  "Room": home.clean_room(r), "Id": i}
                 for r, devs in app.items() for d, i in devs]
        home.write_csv(APP_ROOMS_CSV, home.APP_ROOM_FIELDS, links)
        for r in added:
            print(f"  + {r['Room']}")
        print(f"  {args.source}: {len([r for r in app if r])} room(s), {len(links)} device(s); "
              f"added {len(added)} room(s) to {ROOMS_CSV} (set each Floor)")
        print("  To rename a room, keep the app's name in Aliases so devices still map.")
        return
    if args.action == "push" and args.source == "ha":
        _push_ha(args, master, rows)
        return
    if args.action == "push" and args.rooms_only and args.source == "tuya":
        _push_tuya_rooms(args, master, rows)
        return
    if args.action == "push" and args.source == "smartthings":
        if not args.rooms_only:
            print("  smartthings: push only sets rooms here; add --rooms-only")
            sys.exit(1)
        _push_smartthings_rooms(args, master, rows)
        return
    if args.action == "push" and args.rooms_only:
        print(f"  {args.source}: push only renames devices here, so --rooms-only has "
              "nothing to do (no rooms API)")
        return
    if args.action == "push":
        import connectors
        if args.source == "kasa":       # local: match by MAC, rename by IP
            plan = home.mac_push_plan(connectors.kasa_discover(), master.values(), rows)
            rename = lambda target, name: connectors.kasa_rename(target, name)  # noqa: E731
        else:
            c = connectors.creds(args.source)
            if not c:
                print(f"  {args.source} is not configured; run: netinv set-cloud {args.source}")
                sys.exit(1)
            app_rooms = home.load_app_rooms(APP_ROOMS_CSV)
            if not any(a["Id"] for a in app_rooms):
                print(f"  no {args.source} device ids yet; run: netinv home rooms --from {args.source}")
                sys.exit(1)
            plan = home.push_plan(args.source, app_rooms, rows, connectors.tuya_names(c))
            rename = lambda target, name: connectors.tuya_rename(c, target, name)  # noqa: E731
        if args.device:
            plan = [p for p in plan if args.device in (p[1], p[2])]
        failed = 0
        for target, old, new in plan:
            if args.dry_run:
                print(f"  would rename '{old}' -> '{new}'")
                continue
            ok, msg = rename(target, new)
            failed += not ok
            print(f"  {'ok  ' if ok else 'FAIL'} '{old}' -> '{new}'" + ("" if ok else f": {msg}"))
        verb = "to rename" if args.dry_run else "renamed"
        print(f"  {args.source}: {len(plan) - failed} {verb}, {failed} failed")
        if failed:
            sys.exit(1)
        return
    if args.action == "draft":
        if not rooms:
            rooms = home.starter_rooms()
            home.write_csv(ROOMS_CSV, home.ROOM_FIELDS, rooms)
            print(f"  wrote {len(rooms)} starter rooms to {ROOMS_CSV} (set each Floor)")
        new = home.draft(master.values(), rooms, rows,
                         home.load_device_rooms(APP_ROOMS_CSV))
        home.write_csv(HOME_CSV, home.HOME_FIELDS, rows + new)
        todo = sum(1 for r in new if home.TODO in (r["Room"], r["Type"]))
        print(f"  added {len(new)} device(s) to {HOME_CSV}; {todo} need a room or type")
        return
    names = {r["Device"] for r in master.values() if r["Device"]}
    errors, warnings = home.check(rooms, rows, names, home.load_types(TYPES_CSV))
    for w in warnings:
        print(f"  warn  {w}")
    for e in errors:
        print(f"  error {e}")
    print(f"  {len(rows)} device(s), {len(rooms)} room(s): "
          f"{len(errors)} error(s), {len(warnings)} warning(s)")
    if errors:
        sys.exit(1)


def _push_tuya_rooms(args, master, rows):
    """`home push --to tuya --rooms-only`: put each Smart Life device in its
    home.csv room, creating Smart Life rooms as needed. Never renames."""
    import connectors
    import home
    c = connectors.creds("tuya")
    if not c:
        print("  tuya is not configured; run: netinv set-cloud tuya")
        sys.exit(1)
    plan = home.app_room_plan("tuya", connectors.tuya_rooms(c), master.values(), rows,
                              home.load_rooms(ROOMS_CSV))
    if args.device:
        plan = [p for p in plan if args.device == p["name"]]
    new_rooms = sorted({p["to"] for p in plan if not p["app_room"]})
    if new_rooms:
        print(f"  {'would create' if args.dry_run else 'creating as needed'} "
              f"Smart Life room(s): {', '.join(new_rooms)}")
    tr = None if args.dry_run else connectors.TuyaRooms(c)
    # One call per room with all its devices: the API replaces a room's list.
    groups = {}
    for p in plan:
        groups.setdefault(p["app_room"] or p["to"], []).append(p)
    checked = failed = 0
    for n, (target, ps) in enumerate(groups.items()):
        whats = [f"'{p['name']}': room '{p['from'] or '-'}' -> '{target}'" for p in ps]
        if args.dry_run:
            for w in whats:
                print(f"  would set {w}")
            continue
        ok, msg = tr.move([p["id"] for p in ps], target)
        # Once: make sure a move takes a device out of its old room rather
        # than adding it to a second one; stop if it does not.
        moved_from = [p for p in ps if p["from"]]
        if ok and moved_from and not checked:
            checked = 1
            p = moved_from[0]
            home_id = tr.home_of[p["id"]]
            old_id = tr.rooms(home_id, fresh=True).get(p["from"].strip())
            if old_id and p["id"] in tr.room_devices(home_id, old_id):
                print(f"  STOP '{p['name']}': still in '{p['from']}' too; not moving the rest")
                sys.exit(1)
        failed += 0 if ok else len(ps)
        for w in whats:
            print(f"  {'ok  ' if ok else 'FAIL'} {w}" + ("" if ok else f": {msg}"))
        if not ok and "quota" in msg.lower():
            # The Tuya cloud project's plan is out of quota: every further
            # call fails the same way. Rerun once it is extended.
            left = sum(len(g) for g in list(groups.values())[n + 1:])
            failed += left
            print(f"  stopping: Tuya project quota; {left} more not tried. Extend the IoT Core "
                  "plan (iot.tuya.com > Cloud > your project > Service API), then rerun.")
            break
    verb = "to move" if args.dry_run else "moved"
    print(f"  tuya: {len(plan) - failed} {verb}, {failed} failed")
    if failed:
        sys.exit(1)


def _push_smartthings_rooms(args, master, rows):
    """`home push --to smartthings --rooms-only`: put each SmartThings device
    in its home.csv room, creating SmartThings rooms as needed. Never renames."""
    import connectors
    import home
    c = connectors.creds("smartthings")
    if not c:
        print("  smartthings is not configured; run: netinv set-cloud smartthings")
        sys.exit(1)
    try:
        st = connectors.SmartThingsRooms(c)
    except Exception as e:  # noqa: BLE001
        print(f"  ! smartthings: {e} (a Personal Access Token lasts 24 hours; "
              "make a new one and run: netinv set-cloud smartthings)")
        sys.exit(1)
    plan = home.app_room_plan("smartthings", st.app_rooms(), master.values(), rows,
                              home.load_rooms(ROOMS_CSV))
    if args.device:
        plan = [p for p in plan if args.device == p["name"]]
    new_rooms = sorted({p["to"] for p in plan if not p["app_room"]})
    if new_rooms:
        print(f"  {'would create' if args.dry_run else 'creating as needed'} "
              f"SmartThings room(s): {', '.join(new_rooms)}")
    failed = 0
    for p in plan:
        target = p["app_room"] or p["to"]
        what = f"'{p['name']}': room '{p['from'] or '-'}' -> '{target}'"
        if args.dry_run:
            print(f"  would set {what}")
            continue
        ok, msg = st.move([p["id"]], target)
        failed += not ok
        print(f"  {'ok  ' if ok else 'FAIL'} {what}" + ("" if ok else f": {msg}"))
    verb = "to move" if args.dry_run else "moved"
    print(f"  smartthings: {len(plan) - failed} {verb}, {failed} failed")
    if failed:
        sys.exit(1)


def ha_apply_plan(c, plan, create_areas=False, dry_run=False, say=print):
    """Carry out a home.ha_push_plan() in Home Assistant: each device's
    name_by_user and area_id. With create_areas, an area HA lacks is created
    first (not in a dry run); without it, that area change is skipped.
    Returns (done, failed, created area names)."""
    import connectors
    missing = sorted({p["area"] for p in plan if p["area"] and not p["area_id"]})
    made = []
    if missing and create_areas and not dry_run:
        res = connectors.ha_call(c, [{"type": "config/area_registry/create", "name": a}
                                     for a in missing])
        new_ids = {m["name"].lower(): m["area_id"] for m in res}
        for p in plan:
            if p["area"] and not p["area_id"]:
                p["area_id"] = new_ids.get(p["area"].lower())
        made = [m["name"] for m in res]
    done = failed = 0
    for p in plan:
        change = {}
        if p["name"]:
            change["name_by_user"] = p["name"]
        if p["area"] and (p["area_id"] or (create_areas and dry_run)):
            change["area_id"] = p["area_id"]
        if not change:
            continue
        what = f"'{p['old']}': " + ", ".join(
            ([f"name -> '{p['name']}'"] if "name_by_user" in change else [])
            + ([f"area '{p['old_area'] or '-'}' -> '{p['area']}'"] if "area_id" in change else []))
        if dry_run:
            say(f"  would set {what}")
            done += 1
            continue
        try:
            connectors.ha_call(c, [{"type": "config/device_registry/update",
                                    "device_id": p["id"], **change}])
            say(f"  ok   {what}")
            done += 1
        except Exception as e:  # noqa: BLE001
            say(f"  FAIL {what}: {e}")
            failed += 1
    return done, failed, made


def _push_ha(args, master, rows):
    """`home push --to ha`: set each matched device's name and area in Home
    Assistant (and so in Google/Alexa/Apple Home through HA's integrations)."""
    import connectors
    import home
    c = connectors.creds("ha")
    if not c:
        print("  ha is not configured; run: netinv set-cloud ha")
        sys.exit(1)
    try:
        devices, areas = connectors.ha_registry(c)
    except Exception as e:  # noqa: BLE001
        print(f"  ! ha: {e}")
        sys.exit(1)
    plan = home.ha_push_plan(devices, areas, master.values(), rows, home.load_rooms(ROOMS_CSV))
    if args.rooms_only:                 # keep every HA name as it is
        plan = [{**p, "name": None} for p in plan if p["area"]]
    if args.device:
        plan = [p for p in plan if args.device in (p["old"], p["name"])]
    missing = sorted({p["area"] for p in plan if p["area"] and not p["area_id"]})
    if missing and not args.create_areas:
        print(f"  no HA area yet for: {', '.join(missing)} "
              "(add --create-areas to create them; those area changes are skipped)")
    done, failed, made = ha_apply_plan(c, plan, create_areas=args.create_areas,
                                       dry_run=args.dry_run, say=print)
    if made:
        print(f"  created {len(made)} HA area(s): {', '.join(made)}")
    matched = home.ha_match(devices, master.values())
    by_mac = sum(1 for d in devices if d["id"] in matched and d["mac"])
    print(f"  ha: {done} {'to change' if args.dry_run else 'changed'}, {failed} failed; "
          f"{len(matched)} of {len(devices)} HA devices matched "
          f"({by_mac} by MAC, {len(matched) - by_mac} by name)")
    if failed:
        sys.exit(1)


def cmd_report(args):
    master = load_master()
    enrich_vendors(master)
    # refresh status against STALE_DAYS without scanning
    for row in master.values():
        if row["Status"] != "online":
            row["Status"] = stale_status(row["LastSeen"], is_guest(row))
    save_master(master)
    write_reports(master)


def cmd_set_router_password(args):
    """Store the router login in the macOS Keychain as an internet-password."""
    import getpass
    user = args.user or input("Router username [admin]: ").strip() or "admin"
    pw = getpass.getpass(f"Router password for {ROUTER_HOST} (account '{user}'): ")
    if not pw:
        print("  aborted: empty password")
        return
    try:
        store_router_creds(user, pw)
        print(f"  stored router credentials for {ROUTER_HOST} in Keychain (account '{user}')")
    except RuntimeError as e:
        print(f"  ! failed to store: {e}")


def store_router_creds(user, pw):
    """The gateway login into the Keychain (an internet-password for
    ROUTER_HOST), replacing one stored under another user. Raises
    RuntimeError if the Keychain refuses."""
    import connectors
    connectors.KC_CHANGES[0] += 1
    old = keychain_creds()[0]
    if old and old != user:
        subprocess.run(["security", "delete-internet-password", "-s", ROUTER_HOST, "-a", old],
                       capture_output=True, text=True)
    r = subprocess.run(
        ["security", "add-internet-password", "-s", ROUTER_HOST,
         "-a", user, "-w", pw, "-U", "-l", f"{ROUTER_HOST} (router admin)"],
        capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or "the Keychain refused")
    if os.path.exists(ROUTER_COOLDOWN_FILE):   # a new password earns a fresh try
        os.remove(ROUTER_COOLDOWN_FILE)


CLOUD_REF = os.path.join(DATA_DIR, "cloud_devices.csv")


def cmd_blink_login(args):
    """Interactive Blink 2FA login (run in a real terminal)."""
    import connectors
    connectors.blink_login_interactive()


def cmd_govee_login(args):
    """Log in to the Govee app API once, entering the emailed code if Govee
    asks for one, and cache the token so monitor runs need no code."""
    import connectors
    c = connectors.creds("govee-app")
    if not c:
        sys.exit("  govee-app not configured: run  netinv set-cloud govee-app")
    try:
        connectors.govee_app_login(c)
    except connectors.GoveeCodeRequired:
        code = input("  Govee emailed you a verification code. Enter it: ").strip()
        if not code:
            sys.exit("  aborted (no code)")
        connectors.govee_app_login(c, code)
    except RuntimeError as e:
        sys.exit(f"  ! {e}")
    readings = connectors.battery_govee_app(c)
    print(f"  logged in; {len(readings)} Govee sensor(s):")
    for rd in readings:
        state = "online" if rd["online"] else "OFFLINE" if rd["online"] is False else "?"
        print(f"    {rd['name'][:30]:30} {rd['model']:6} {state:7} battery "
              f"{rd['level'] if rd['level'] is not None else '-'}  last report {rd['seen'] or '-'}")


def cmd_set_cloud(args):
    """Store a cloud connector's credentials in the macOS Keychain."""
    import getpass
    import connectors
    prov = args.provider
    if prov not in connectors.PROVIDERS:
        print(f"  unknown provider '{prov}'. Options: {', '.join(connectors.PROVIDERS)}")
        return
    for field, is_secret, prompt in connectors.PROVIDERS[prov]:
        val = getpass.getpass(f"{prompt}: ") if is_secret else input(f"{prompt}: ").strip()
        if not val:
            print(f"  aborted: '{field}' empty")
            return
        connectors.kc_set(prov, field, val)
    print(f"  stored {prov} credentials in Keychain (service netinv-cloud-{prov})")


def _adjacent_mac(mac, master):
    """The one inventory MAC that differs from `mac` by 1 in its last byte.
    Clouds often report a device's base MAC (Wemo via SmartThings, the
    Formuler via Home Assistant) while its Wi-Fi interface is base+1. Two
    candidates is ambiguous -> ''."""
    try:
        head, last = mac[:-2], int(mac[-2:], 16)
    except ValueError:
        return ""
    near = [f"{head}{last + d:02X}" for d in (-1, 1) if 0 <= last + d <= 255]
    hits = [m for m in near if m in master]
    return hits[0] if len(hits) == 1 else ""


CLOUD_REF_FIELDS = ("Provider", "Name", "Model", "MAC", "IP", "Owner")


def load_cloud_ref():
    """The reference list of name-only cloud devices."""
    if not os.path.exists(CLOUD_REF):
        return []
    with open(CLOUD_REF, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f, delimiter=";"))


def write_cloud_ref(ran, items):
    """Replace the rows of the providers in `ran` with `items`; providers not
    in this run (e.g. `netinv cloud govee` alone) keep their earlier rows."""
    import io
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(CLOUD_REF_FIELDS)
    for r in load_cloud_ref():
        if r.get("Provider") not in ran:
            w.writerow([r.get(k, "") for k in CLOUD_REF_FIELDS])
    for it in items:
        w.writerow([it["provider"], it["name"], it["model"], it["mac"], it["ip"], it.get("owner", "")])
    store.write_text(CLOUD_REF, out.getvalue())


def read_apple_list(path):
    """[(name, model, owner)] from a `Name;Model;Owner` CSV of an Apple device
    list (Owner, a Family Sharing member, may be left out).
    Exits on a file that isn't one, so a bad read can't empty the list."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        rd = csv.DictReader(f, delimiter=";")
        if not {"Name", "Model"} <= set(rd.fieldnames or ()):
            sys.exit("  ! not an Apple device list: the first line must be Name;Model")
        rows = [tuple((r.get(k) or "").strip() for k in ("Name", "Model", "Owner")) for r in rd]
    rows = [r for r in rows if r[0]]
    if not rows:
        sys.exit("  ! the list has no devices; nothing changed")
    return rows


def cmd_apple_import(args):
    """Update the saved Apple devices (cloud_devices.csv) from a list read off
    Apple's own pages. A preview unless --apply; the inventory is never
    changed, only compared."""
    import collections
    import connectors
    new = read_apple_list(args.file)
    old = [tuple(r.get(k) or "" for k in ("Name", "Model", "Owner")) for r in load_cloud_ref()
           if r.get("Provider") == "apple"]
    was, now = collections.Counter(old), collections.Counter(new)
    key = lambda n: re.sub(r"[^a-z0-9]", "", (n or "").lower())  # noqa: E731
    known = collections.defaultdict(list)
    for mac, row in load_master().items():
        for k in {key(row["Device"]), key(row["Hostname"])} - {""}:
            known[k].append(f"{row['Device'] or '(unnamed)'} [{row['Status']}]")
    print(f"  {len(new)} Apple device(s) in the list, {len(old)} saved before")
    line = lambda d: f"{d[2][:9]:9} {d[0][:28]:28} {d[1][:22]:22}"  # noqa: E731
    for d, n in sorted(now.items(), key=lambda x: (x[0][2], x[0])):
        print(f"  {'+' if n > was[d] else ' '} {line(d)} {', '.join(known.get(key(d[0]), [])) or '-'}"
              + (f" (x{n})" if n > 1 else ""))
    for d, n in sorted((was - now).items()):
        print(f"  - {line(d)} no longer listed" + (f" (x{n})" if n > 1 else ""))
    print(f"  {sum((now - was).values())} added, {sum((was - now).values())} removed "
          "(a renamed device counts as both)")
    if not args.apply:
        print("  preview only: add --apply to save it")
        return
    write_cloud_ref({"apple"}, [dict(connectors._item("apple", n, model=m), owner=o) for n, m, o in new])
    print(f"  saved to {CLOUD_REF}")


def cloud_merge(master, items):
    """Merge cloud connector results into the inventory. Cloud names are the
    user's own app names, so they fill a blank Device and update Hostname.
    Unmatched (no MAC/IP) items go to cloud_devices.csv as a reference list."""
    import home
    ip2mac = arp_table()
    matched = 0
    ref = []
    ran = {it["provider"] for it in items}
    # This run's providers replace their own AppNames entries everywhere (a
    # device removed from an app loses that name); other providers' stay.
    apps = {}
    for mac, row in master.items():
        a = home.parse_app_names(row.get("AppNames", ""))
        apps[mac] = {p: n for p, n in a.items() if p not in ran}
    for it in items:
        mac = norm_mac(it["mac"]) if it["mac"] else ""
        if mac.count(":") != 5 and it["ip"]:
            mac = ip2mac.get(it["ip"], "")
        if mac and mac not in master:
            mac = _adjacent_mac(mac, master) or mac
        # Only enrich devices already on the network. A cloud account also lists
        # Zigbee/BLE sub-devices (no WiFi MAC) and devices whose id-derived MAC
        # we can't confirm -> those go to the reference list, never new rows.
        if not mac or mac not in master:
            ref.append(it)
            continue
        row = master[mac]
        if it["ip"]:
            row["IP"] = it["ip"]
        # >=: a name the user typed in an app ('Garage') beats an equally
        # scored network hostname ('HS200-47').
        if it["name"] and name_quality(it["name"]) >= name_quality(row["Hostname"]):
            row["Hostname"] = it["name"]
        if not row["Device"] and it["name"]:        # adopt the app's name
            row["Device"] = it["name"]
        srcs = set(filter(None, row["Source"].split("+"))) | {it["provider"]}
        row["Source"] = "+".join(sorted(srcs))
        if it["name"]:
            apps[mac][it["provider"]] = it["name"]
        matched += 1
    for mac, row in master.items():
        row["AppNames"] = home.format_app_names(apps.get(mac, {}))

    write_cloud_ref(ran, ref)
    print(f"  cloud: matched {matched} to MACs; {len(ref)} name-only -> {CLOUD_REF}")
    return matched


def cmd_blink_locate(args):
    """Wake each Blink camera in turn and record which MAC/IP it joins with.
    --apply writes the Blink names in by MAC, as `cloud blink` would."""
    import connectors
    c = connectors.creds("blink")
    if c is None:
        print("  blink is not configured; run: netinv set-cloud blink")
        sys.exit(1)
    sweep = lambda: live_hosts(args.via, args.key)  # noqa: E731
    up = sweep()
    print(f"  {len(up)} hosts answer a sweep of {SUBNET}"
          + (f" (run on {args.via})" if args.via else ""))
    if not args.via and len(up) < 40:
        print("  ! few hosts answer a non-root sweep (IoT devices ignore TCP pings);"
              " pass --via user@host for a root ARP sweep from a LAN machine")
    res = connectors.blink_locate(c, sweep, only=args.camera or None,
                                  wait=args.wait, settle=args.settle, vendor=oui_lookup)
    master = load_master()
    print(f"\n  {'Blink camera':22} {'how':22} {'MAC':17} {'IP':15} inventory")
    for r in res:
        row = master.get(norm_mac(r["mac"])) if r["mac"] else None
        print(f"  {r['name'][:22]:22} {r['how'][:22]:22} {r['mac'] or '-':17} "
              f"{r['ip'] or '-':15} {(row['Device'] or '(unnamed)') if row else ''}")
    if args.apply:
        items = [connectors._item("blink", r["name"], mac=r["mac"], ip=r["ip"], model=r["kind"])
                 for r in res if r["mac"]]
        cloud_merge(master, items)
        save_master(master)
        write_reports(master)


TRAFFIC_JSON = os.path.join(DATA_DIR, "traffic.json")      # last `traffic` run
# `netinv traffic` captures here by default (e.g. the Pi, which hears the LAN
# without sudo prompts); the ssh key falls back to sync_key.
TRAFFIC_VIA = _cfg("traffic_via", "NETINV_TRAFFIC_VIA", "")
# `watch` refreshes traffic.json this often while traffic_via is set ('off' = never),
# listening for TRAFFIC_SECONDS each time.
TRAFFIC_EVERY = _cfg("traffic_every", "NETINV_TRAFFIC_EVERY", "1h")
TRAFFIC_SECONDS = int(_cfg("traffic_seconds", "NETINV_TRAFFIC_SECONDS", "120"))
TRAFFIC_LOCK = os.path.join(DATA_DIR, ".traffic.running")  # one capture at a time


class TrafficError(Exception):
    pass


def traffic_running():
    """{'started', 'seconds', 'via'} while a capture runs in any process, else None.
    A lock older than the capture plus two minutes is a crashed run's."""
    try:
        with open(TRAFFIC_LOCK) as f:
            info = json.load(f)
        age = time.time() - os.path.getmtime(TRAFFIC_LOCK)
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict) or age > float(info.get("seconds") or 120) + 120:
        return None
    return info


def traffic_can_run():
    """Whether this copy can capture on its own: through traffic_via, or as root."""
    return bool(TRAFFIC_VIA) or os.geteuid() == 0


def _traffic_names(master):
    names = {m: (r["Device"] or r["Hostname"]) for m, r in master.items()
             if r["Device"] or r["Hostname"]}
    ips = {m: r["IP"] for m, r in master.items() if is_lan_ip(r["IP"])}
    return names, ips


def run_traffic(seconds=TRAFFIC_SECONDS, via=None, iface=None, key=None, pcap=None,
                say=print):
    """Capture (or read a pcap), analyse, check against the inventory and save
    traffic.json. Returns the stats; raises TrafficError with a readable reason."""
    import traffic
    via = TRAFFIC_VIA if via is None else via
    if via in ("", "local", "-"):
        via = ""
    # "sudo": capture on this machine through passwordless sudo (the Pi's
    # sources service; the same command the Mac runs on it over ssh)
    local_sudo = via == "sudo"
    seconds = max(10, min(int(seconds), 1800))
    if not pcap:
        if traffic_running():
            raise TrafficError("a capture is already running; try again in a few minutes")
        try:
            os.unlink(TRAFFIC_LOCK)              # a stale one (traffic_running said so)
        except OSError:
            pass
        try:
            fd = os.open(TRAFFIC_LOCK, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            raise TrafficError("a capture is already running; try again in a few minutes")
        with os.fdopen(fd, "w") as f:
            json.dump({"started": now_stamp(), "seconds": seconds, "via": via or "here"}, f)
    try:
        if pcap:
            with open(pcap, "rb") as f:
                stats = traffic.analyze(traffic.read_pcap(f), subnet=SUBNET, iface=pcap)
        elif via:
            key = key or SYNC_KEY
            iface = iface or "auto"
            say(f"  capturing {seconds}s on {'this machine' if local_sudo else via} ({iface}) …")
            if local_sudo:
                cmd = ["sudo", "-n", "python3", "-", "--capture", iface, str(seconds),
                       "--subnet", SUBNET]
            else:
                cmd = (["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
                       + (["-i", os.path.expanduser(key)] if key else [])
                       + [via, f"sudo -n python3 - --capture {iface} {seconds} --subnet {SUBNET}"])
            with open(traffic.__file__, "rb") as src:     # sent as the remote script
                r = subprocess.run(cmd, stdin=src, capture_output=True, timeout=seconds + 60)
            if r.returncode != 0:
                raise TrafficError(f"capture on {via} failed: "
                                   f"{r.stderr.decode(errors='replace').strip()[-400:]} "
                                   f"(it needs passwordless sudo and python3 there)")
            stats = json.loads(r.stdout)
            stats["via"] = via
        else:
            iface = iface or traffic.default_iface()
            say(f"  capturing {seconds}s on {iface} …")
            stats = traffic.analyze(traffic.live(iface, seconds),
                                    traffic.iface_mac(iface), SUBNET, iface)
    except PermissionError as e:
        raise TrafficError(f"can't capture here without root ({str(e).splitlines()[0]}); "
                           f"run it with sudo, or capture on a LAN machine that can: "
                           f"--via user@host (or traffic_via in ~/.netinv/config)")
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        raise TrafficError(str(e))
    finally:
        if not pcap:
            try:
                os.unlink(TRAFFIC_LOCK)
            except OSError:
                pass
    master = load_master()
    traffic.refine(stats, {m: r["IP"] for m, r in master.items()
                           if r["Status"] == "online" and is_lan_ip(r["IP"])})
    if not pcap:                         # which copy took it, for the page
        stats["by"] = {"node": NODE, "label": node_label(NODE),
                       "host": socket.gethostname().split(".")[0][:40], "how": _capture_how()}
    store.write_text(TRAFFIC_JSON, json.dumps(stats, indent=1))
    return stats


def traffic_refresh():
    """One background capture for watch / the page's Run now; logs the outcome."""
    try:
        stats = run_traffic(say=lambda m: None)
    except TrafficError as e:
        warn(f"traffic: {e}")
        return None
    n = {s: sum(1 for i in stats["issues"] if i["severity"] == s) for s in ("high", "medium")}
    log(f"traffic: {stats['frames']} packets in {stats['seconds']:.0f}s, "
        f"{n['high']} high / {n['medium']} medium issue(s)")
    return stats


# `watch` keeps a listener running on traffic_via that hears every DHCP/ARP
# announcement, so a device online for two minutes between polls still counts.
LISTEN = _cfg("listen", "NETINV_LISTEN", "yes").lower() not in ("no", "off", "0", "false")


class JoinListener:
    """A long-running `traffic.py --listen` on the traffic_via host, piped over
    ssh. drain() hands each poll the devices heard since the last one. If the
    remote side dies it's restarted, at most once a minute."""

    RESTART_GAP = 60

    def __init__(self, via, key=None, iface="auto"):
        self.via, self.key, self.iface = via, key, iface
        self.proc = None
        self.started = 0.0
        self.heard = {}                     # MAC -> {"ip", "how", "ts"}
        self.lock = threading.Lock()
        self.warned = False

    def _cmd(self):
        return (["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                 "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3"]
                + (["-i", os.path.expanduser(self.key)] if self.key else [])
                + [self.via, f"sudo -n python3 -u - --listen {self.iface} 0"])

    def ensure(self):
        """Start (or restart) the remote listener if it isn't running."""
        if self.proc and self.proc.poll() is None:
            return
        if self.proc is not None:
            err = (self.proc.stderr.read() or b"").decode(errors="replace").strip()
            if not self.warned:
                warn(f"listen: listener on {self.via} stopped"
                     + (f": {err.splitlines()[-1][:200]}" if err else ""))
                self.warned = True
            self.proc = None
        if time.time() - self.started < self.RESTART_GAP:
            return
        import traffic
        self.started = time.time()
        try:
            with open(traffic.__file__, "rb") as src:
                self.proc = subprocess.Popen(self._cmd(), stdin=src,
                                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as e:
            warn(f"listen: can't start on {self.via}: {e}")
            self.proc = None
            return
        threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()

    def _read(self, proc):
        for line in proc.stdout:
            try:
                h = json.loads(line)
                mac = norm_mac(h["mac"])
            except (ValueError, KeyError, TypeError):
                continue
            with self.lock:
                prev = self.heard.get(mac, {})
                self.heard[mac] = {"ip": h.get("ip") or prev.get("ip", ""),
                                   "how": h.get("how", ""), "ts": h.get("ts", 0)}
            self.warned = False

    def drain(self):
        """Sightings for everything heard since the last drain."""
        with self.lock:
            got, self.heard = self.heard, {}
        return [{"mac": m, "ip": h["ip"] if is_lan_ip(h["ip"]) else "", "vendor": "",
                 "hostname": "", "source": "listen", "online": True}
                for m, h in got.items()]

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


def api_traffic():
    """GET /api/traffic: the last run as the Traffic page shows it."""
    import traffic
    try:
        with open(TRAFFIC_JSON) as f:
            stats = json.load(f)
    except (OSError, ValueError):
        stats = None
    import sources
    out = {"captured_at": None}
    if isinstance(stats, dict):
        out = traffic.view(stats, *_traffic_names(load_master()))
        out["where"] = str(out.get("where") or "").split("@")[-1]   # no ssh user
        out["by"] = stats.get("by") or {}
    run = check_node("traffic")
    nodes = sources.load_nodes(NODES_JSON)
    if not _reported_by_runner(nodes):
        nodes[NODE] = dict(node_info(), node=NODE, at=now_stamp().replace(" ", "T"))
    where = []
    for n in sources.NODE_NAMES:
        info = nodes.get(n)
        ok, why = sources.can_run("traffic", dict(info, node=n) if info else None)
        where.append({"node": n, "label": node_label(n), "can": ok, "why": why,
                      "host": (info or {}).get("host", ""), "ip": (info or {}).get("ip", ""),
                      "capture": (info or {}).get("capture", ""),
                      "every": (info or {}).get("traffic_every", ""),
                      "heard": (info or {}).get("at", "")})
    me = next(w for w in where if w["node"] == run)
    running = traffic_running()
    if running:
        running = dict(running, via=str(running.get("via") or "").split("@")[-1])
    out.update(running=running, runs_on=run, runs_on_label=node_label(run), places=where,
               here=NODE, state=sources.state(sources.load(SOURCES_CSV).get("traffic")),
               can_run=me["can"], every=me["every"])
    return out


def cmd_traffic(args):
    """Sample the wire: services by bandwidth, top broadcast senders, and
    misconfigurations visible in broadcast traffic (traffic.py)."""
    import traffic
    try:
        stats = run_traffic(args.seconds, args.via, args.iface, args.key, args.pcap,
                            say=lambda m: print(m, flush=True))
    except TrafficError as e:
        sys.exit(f"  traffic: {e}")
    if args.json:
        print(json.dumps(stats, indent=1))
        return
    names, _ = _traffic_names(load_master())
    print(traffic.render(stats, names, top=args.top))


def cmd_cloud(args):
    import connectors
    providers = args.providers or [p for p in connectors.configured_providers()
                                   if p in connectors.DISCOVERERS]
    unknown = [p for p in providers if p not in connectors.DISCOVERERS]
    if unknown:
        print(f"  unknown provider(s): {', '.join(unknown)}. "
              f"Options: {', '.join(connectors.DISCOVERERS)}")
        sys.exit(2)
    if not providers:
        print("  no cloud connectors configured. Run: ./netinv.py set-cloud <provider>")
        return
    items = connectors.discover(providers)
    master = load_master()
    cloud_merge(master, items)
    save_master(master)
    write_reports(master)
    unnamed = sum(1 for r in master.values() if not r["Device"])
    print(f"\n  {len(master)} MACs in {MASTER}  ·  {unnamed} still unnamed")


# --------------------------------------------------------------------------- #
# page theme: the logo's ink and teal (assets/brand), the same tokens as the
# iOS app's app/lib/theme.dart. Each page's own CSS uses these variables; this
# block comes last in its <style>, so the shared rules win.
# --------------------------------------------------------------------------- #
_LOGO_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 96" width="{s}" height="{s}" '
    'aria-hidden="true"><defs><linearGradient id="niG" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0" stop-color="#5eead4"/><stop offset="1" stop-color="#2dd4bf"/>'
    '</linearGradient></defs><rect width="96" height="96" rx="22" fill="#0c111a"/>'
    '<rect x=".75" y=".75" width="94.5" height="94.5" rx="21.25" fill="none" stroke="#1e2a3c"/>'
    '<g fill="none" stroke="url(#niG)" stroke-linecap="round" opacity=".3" stroke-width="2">'
    '<path d="M31 62a24 24 0 0 1 34 0"/><path d="M24 69a34 34 0 0 1 48 0"/></g>'
    '<g stroke="url(#niG)" stroke-width="1.8" opacity=".55"><path d="M48 48L26 30M48 48l22-18M48 48v-22"/></g>'
    '<g fill="none" stroke="url(#niG)" stroke-width="2.2" stroke-linejoin="round">'
    '<rect x="17" y="20" width="18" height="13" rx="2.5"/><rect x="61" y="20" width="18" height="13" rx="2.5"/>'
    '<rect x="42" y="12" width="12" height="17" rx="3"/></g>'
    '<circle cx="48" cy="48" r="9.5" fill="#0c111a" stroke="url(#niG)" stroke-width="2.6"/>'
    '<circle cx="48" cy="48" r="3.4" fill="url(#niG)"/>'
    '<path d="M33 79h30" stroke="#3fe0cb" stroke-width="2.6" stroke-linecap="round"/>'
    '<path d="M40 86h16" stroke="#3fe0cb" stroke-width="2.2" stroke-linecap="round" opacity=".45"/></svg>')

def _logo(size):
    """The logo at `size` px. Under ~48 px its 2-unit strokes fall below a
    pixel and the devices vanish, so small copies draw them heavier."""
    svg = _LOGO_SVG.format(s=size)
    if size < 48:
        svg = re.sub(r'stroke-width="([\d.]+)"',
                     lambda m: f'stroke-width="{float(m.group(1)) * 1.9:g}"', svg)
    return svg


_THEME_CSS = """
:root{--bg:#0b1220;--surface:#111a2b;--surface-2:#16223a;--line:#223148;--hover:#172a40;
 --text:#e2e8f0;--muted:#94a3b8;--faint:#64748b;--accent:#2dd4bf;--accent-soft:#5eead4;
 --accent-ink:#04211d;--good:#34d399;--fair:#fbbf24;--weak:#f87171;--head:var(--surface-2);
 --warn-bg:rgba(251,191,36,.10);--warn-line:rgba(251,191,36,.35);color-scheme:dark}
/* light: the device's setting (system), or picked with the header button */
:root[data-theme=light]{--bg:#f5f7fb;--surface:#ffffff;--surface-2:#eef2f7;--line:#d6dde8;--hover:#e7f0f6;--text:#0f172a;--muted:#475569;--faint:#64748b;--accent:#0f766e;--accent-soft:#0d9488;--accent-ink:#ffffff;--good:#047857;--fair:#b45309;--weak:#b91c1c;--warn-bg:rgba(180,83,9,.08);--warn-line:rgba(180,83,9,.35);color-scheme:light}
@media (prefers-color-scheme: light){:root:not([data-theme=dark]){--bg:#f5f7fb;--surface:#ffffff;--surface-2:#eef2f7;--line:#d6dde8;--hover:#e7f0f6;--text:#0f172a;--muted:#475569;--faint:#64748b;--accent:#0f766e;--accent-soft:#0d9488;--accent-ink:#ffffff;--good:#047857;--fair:#b45309;--weak:#b91c1c;--warn-bg:rgba(180,83,9,.08);--warn-line:rgba(180,83,9,.35);color-scheme:light}}
html{background:var(--bg)}
body{background:var(--bg);color:var(--text);margin:0 auto;padding:0 16px 2rem;
 font:13px/1.4 system-ui,-apple-system,"Segoe UI",sans-serif}
header.top{display:flex;align-items:center;gap:6px 18px;flex-wrap:wrap;padding:10px 0;
 margin-bottom:.8rem;border-bottom:1px solid var(--line)}
.brand{display:flex;align-items:center;gap:9px;color:var(--text);text-decoration:none;
 font-weight:600;font-size:15px;letter-spacing:.01em}
.brand svg{display:block;border-radius:7px}
.brand b{color:var(--accent);font-weight:600}
nav.tabs{display:flex;gap:2px;flex-wrap:wrap}
header.top .ver{margin-left:auto;font:11.5px ui-monospace,Menlo,monospace;color:var(--muted);text-decoration:none;
 border:1px solid var(--line);border-radius:6px;padding:1px 6px;white-space:nowrap}
header.top .ver:hover{color:var(--accent);border-color:var(--accent)}
header.top .thm{background:none;border:1px solid var(--line);border-radius:6px;color:var(--muted);cursor:pointer;
 font:12px system-ui;padding:1px 7px}
header.top .thm:hover{color:var(--accent);border-color:var(--accent)}
nav.tabs a{color:var(--muted);text-decoration:none;padding:6px 11px;border-radius:7px}
nav.tabs .sep{width:1px;align-self:stretch;margin:5px 6px;background:var(--line)}
nav.tabs a:hover{color:var(--text);background:var(--surface)}
nav.tabs a.on{color:var(--accent);background:rgba(45,212,191,.12)}
nav.tabs .nb{display:inline-block;min-width:16px;margin-left:5px;padding:0 5px;border-radius:8px;background:var(--weak);color:#fff;font-size:11px;line-height:16px;text-align:center;font-weight:600}
h1{font-size:1.15rem;font-weight:600;color:var(--text)}
h2,h3{color:var(--text)}
a{color:var(--accent-soft)}
#sum{color:var(--muted)}#sum b{color:var(--text)}
input,select,textarea{background:var(--surface);color:var(--text);border:1px solid var(--line)}
input::placeholder,textarea::placeholder{color:var(--faint)}
input:focus,select:focus,textarea:focus{outline:2px solid rgba(45,212,191,.4);outline-offset:0;border-color:var(--accent)}
.btn{background:var(--surface);color:var(--text);border-color:var(--line)}
.btn:hover{border-color:var(--accent)}
.btn.pri,.chip.on,.seg .btn.on,#ed .pri{background:var(--accent);color:var(--accent-ink);
 border-color:var(--accent);font-weight:600}
.chip{background:var(--surface);border-color:var(--line);color:var(--muted)}
.chip:hover{color:var(--text)}
.wrap{border-color:var(--line);background:var(--surface)}
thead th{background:var(--surface-2);color:var(--muted);font-weight:600;border-bottom:1px solid var(--line)}
th,td{border-bottom-color:var(--line)}
tr.f th{background:var(--surface)}
tr.grp td,tr.grp{background:var(--surface-2)!important;color:var(--text)}
.pill{background:var(--surface-2);color:var(--muted)}
.meter{background:var(--accent)}
.sev{color:var(--bg)}
.room{background:var(--surface);border-color:var(--line)}
.room h2{background:var(--surface-2);color:var(--text);border-bottom:1px solid var(--line)}
.room.unassigned h2{background:color-mix(in srgb,var(--fair) 16%,var(--surface));color:var(--fair)}
.room.over{background:var(--hover);outline-color:var(--accent)}
.dev{background:var(--bg)}
dialog{background:var(--surface);color:var(--text);border:1px solid var(--line)}
dialog::backdrop{background:rgba(2,6,14,.6)}
#menu,#ed form{background:var(--surface);border-color:var(--line);color:var(--text)}
#ed{background:rgba(2,6,14,.6)}
code{background:var(--surface-2);color:var(--accent-soft)}
::selection{background:rgba(45,212,191,.3)}
#toast{position:fixed;left:50%;bottom:18px;transform:translateX(-50%);z-index:99;max-width:min(560px,92vw);padding:9px 14px;
 border-radius:8px;border:1px solid var(--line);background:var(--surface-2);color:var(--text);font:13px system-ui;
 box-shadow:0 6px 24px rgba(0,0,0,.35);cursor:pointer}
#toast.bad{border-color:var(--weak);color:var(--weak)}#toast[hidden],#stale[hidden]{display:none}
#stale{margin:0 0 .6rem;padding:6px 12px;border-radius:6px;background:var(--warn-bg);border:1px solid var(--warn-line);color:var(--fair);font:13px system-ui}
"""

# The everyday pages first, then (after a divider) how the data is gathered.
# The app's bottom bar keeps the same order.
_PAGE_TABS = (("devices", "./", "Devices"), ("rooms", "rooms", "Rooms"),
              ("tree", "tree", "Tree"),
              ("batteries", "batteries", "Batteries"), ("people", "people", "People"),
              ("traffic", "traffic", "Traffic"), ("sources", "sources", "Sources"),
              ("status", "status", "Status"), ("help", "help", "Help"))
_TABS_DIVIDER_BEFORE = "traffic"
_TAB_BADGES = {"status": "navbad", "batteries": "navbat"}


def render_page(page, active, writable=False, ro_note=None):
    """A page template -> its HTML: the theme and the logo header in, the
    writable flag and the write helper filled. ro_note replaces the pages'
    read-only hints (which say how to turn writes on)."""
    from urllib.parse import quote
    icon = ('<link rel=icon href="data:image/svg+xml,'
            + quote(_logo(32), safe=" =:/") + '">')
    tabs = "".join(('<span class=sep aria-hidden=true></span>' if key == _TABS_DIVIDER_BEFORE else '')
                   + f'<a href="{href}"' + (' class=on aria-current=page' if key == active else '')
                   + f'>{label}'
                   + (f'<span class=nb id={_TAB_BADGES[key]} hidden></span>' if key in _TAB_BADGES else '')
                   + '</a>' for key, href, label in _PAGE_TABS)
    # On every page: Status counts the sources failing or out of date,
    # Batteries the tracked devices at or below their low level.
    badge = ("<script>(()=>{const put=(id,n,t)=>{const b=document.getElementById(id);"
             "if(n&&b){b.textContent=n;b.title=t;b.hidden=false}};"
             "getJSON('api/health').then(H=>{const n=H.filter(h=>h.state=='failing'||h.state=='idle').length;"
             "put('navbad',n,n+' data source'+(n>1?'s':'')+' failing or out of date')}).catch(()=>{});"
             "getJSON('api/batteries').then(B=>{const n=(B.devices||[]).filter(s=>s.tracked&&batteryLow(s)).length;"
             "put('navbat',n,n+' batter'+(n>1?'ies':'y')+' low')}).catch(()=>{})})()</script>")
    # which code this copy runs, on every page (Status explains the rest)
    import html as _h
    ver = _h.escape(running_version() or "")
    ver = (f'<a class=ver href="status" title="the version this copy ({_h.escape(node_label(NODE))}) '
           f'runs; Status says whether it is the latest">{ver}</a>' if ver else "")
    # Theme: the device's setting, or light / dark picked here (remembered in
    # this browser). Set before the page draws, so it doesn't flash.
    theme = (f"<script>{_SHARED_JS}</script>"
             "<script>(()=>{let t='';try{t=localStorage.getItem('netinv.theme')||''}catch(e){}"
             "if(t)document.documentElement.dataset.theme=t;"
             "const L={'':'theme: system','light':'theme: light','dark':'theme: dark'};"
             "addEventListener('DOMContentLoaded',()=>{const b=document.getElementById('thm');if(!b)return;"
             "const show=()=>{b.textContent=L[t]||L['']};show();b.onclick=()=>{"
             "t=t===''?'light':t==='light'?'dark':'';"
             "if(t)document.documentElement.dataset.theme=t;else delete document.documentElement.dataset.theme;"
             "try{t?localStorage.setItem('netinv.theme',t):localStorage.removeItem('netinv.theme')}catch(e){}"
             "show()}})})()</script>")
    header = (f'{theme}<header class=top><a class=brand href="./">{_logo(30)}'
              f'<span>net<b>inventory</b></span></a><nav class=tabs>{tabs}</nav>{ver}'
              f'<button class=thm id=thm type=button title="system, light or dark">theme</button>'
              f'</header>{badge}')
    html = (page.replace("__THEME__", _THEME_CSS)
            .replace("<title>", icon + "<title>", 1)
            .replace("</style>", "</style>" + header, 1)
            .replace("__WRITABLE__", "true" if writable else "false")
            .replace("__HISTCSS__", _HISTORY_CSS)
            .replace("__FLAKY__", str(FLAKY_DROPS))
            .replace("__HISTJS__", _HISTORY_JS)
            .replace("__TREEJS__", _TREE_JS))
    for hint in _RO_HINTS if ro_note is not None else ():
        html = html.replace(hint, ro_note)
    return html


_DASHBOARD = """<!doctype html><meta charset=utf-8><title>netinventory</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
:root{--head:var(--surface-2)}
*{box-sizing:border-box}
body{font:13px system-ui;margin:1rem;color:var(--text)}
h1{font-size:1.2rem;margin:.2rem 0}
#sum{color:var(--muted);margin:.2rem 0 .6rem}
.bar{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:.5rem}
.bar input,.bar select{padding:5px 8px;font:13px system-ui;border:1px solid var(--line);border-radius:6px}
#q{width:18rem;flex:0 1 18rem}
.chip{border:1px solid var(--line);border-radius:14px;padding:3px 10px;cursor:pointer;background:var(--surface);user-select:none}
.chip.on{background:var(--head);color:var(--text);border-color:var(--head)}
.spacer{flex:1}
.btn{border:1px solid var(--line);border-radius:6px;padding:4px 9px;background:var(--surface);cursor:pointer}
.wrap{overflow-x:auto;border:1px solid var(--line);border-radius:6px}
table{border-collapse:collapse;width:100%}
th,td{padding:4px 8px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
thead th{background:var(--head);color:var(--text);position:sticky;top:0;cursor:pointer;z-index:2;user-select:none}
th .ar{font-size:10px;opacity:.95}
th .pri{font-size:9px;background:var(--warn-bg);border-radius:6px;padding:0 4px;margin-left:2px}
tr.f th{position:sticky;top:26px;background:var(--surface-2);z-index:1;padding:2px 6px}
tr.f input,tr.f select{width:100%;min-width:70px;padding:2px 4px;font:12px system-ui;border:1px solid var(--line);border-radius:4px}
tbody tr:hover{background:var(--hover)}
tr.ev td{background:var(--surface)}
tr.grp{cursor:pointer;font-weight:600;background:var(--surface-2)!important}
tr.grp:hover td{background:var(--hover)}
tr.grp .roll{font-weight:400;color:var(--muted);margin-left:10px}
.caret{display:inline-block;width:12px}
tr.weak td:first-child{box-shadow:inset 3px 0 var(--weak)}
tr.dim td{color:var(--faint)}
.nn{color:var(--faint);font-size:11.5px;margin-left:4px}
.pill{background:var(--surface-2);border-radius:8px;padding:1px 6px;font-size:12px}
.edit{cursor:pointer;opacity:.35;margin-left:6px}.edit:hover{opacity:1}
.forget{cursor:pointer;margin-left:8px;font-size:.85em;color:var(--faint);text-decoration:underline dotted}.forget:hover{color:inherit}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:5px;vertical-align:middle}
.sig-good{color:var(--good)}.sig-fair{color:var(--fair)}.sig-weak{color:var(--weak);font-weight:600}
tbody tr[data-mac]{cursor:pointer}
.pairs{border:1px solid var(--warn-line);background:var(--warn-bg);border-radius:8px;padding:8px 12px;margin:0 0 .6rem}
.pairs summary{cursor:pointer}
.pairs .pg{display:flex;flex-wrap:wrap;gap:6px 12px;align-items:center;padding:8px 0;border-top:1px solid var(--line)}
.pairs .pg:first-of-type{border-top:0}
.pairs .pm{font:11.5px ui-monospace,Menlo,monospace;color:var(--muted)}
.pairs input{padding:3px 6px;border-radius:5px;min-width:14rem}
.pairs .why{color:var(--muted);font-size:12px}
__HISTCSS__
.amap{border:1px solid var(--line);border-radius:8px;background:var(--surface);padding:6px 10px;margin:0 0 .7rem}
.amap summary{cursor:pointer;font-weight:600}
.amg{display:grid;grid-template-columns:repeat(32,minmax(0,1fr));gap:2px;margin:8px 0 4px;max-width:44rem}
@media (max-width:640px){.amg{grid-template-columns:repeat(16,minmax(0,1fr))}}
.am{display:inline-block;width:10px;height:10px;border-radius:2px;vertical-align:middle;margin-right:4px}
.amg button{aspect-ratio:1;border:0;border-radius:2px;padding:0;cursor:default;min-width:0}
.amg button[data-mac]{cursor:pointer}
.amg button:focus-visible{outline:2px solid var(--accent);outline-offset:1px}
.am.free,.amg .free{background:var(--surface-2)}
.am.on,.amg .on{background:var(--good)}
.am.un,.amg .un{background:var(--good);box-shadow:inset 0 0 0 2px var(--surface)}
.am.off,.amg .off{background:var(--fair);opacity:.75}
.am.gone,.amg .gone{background:var(--faint);opacity:.6}
.am.al,.amg .al{box-shadow:0 0 0 2px var(--weak)}
.amg .edge{background:transparent;border:1px dashed var(--line)}
.amleg{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:12px;color:var(--muted);margin-top:6px}
.amt{font-size:12.5px;color:var(--muted);min-height:1.4em}
__THEME__</style>
<h1>Devices</h1><div id=sum>loading…</div>
<div id=pairs class=pairs hidden></div>
<div id=flaky class=pairs hidden></div>
<details id=amap class=amap><summary>Address map <span class=dim id=ams></span></summary>
<div class=amleg><span><i class="am on"></i>online</span><span><i class="am un"></i>online, unnamed</span>
<span><i class="am off"></i>offline</span><span><i class="am gone"></i>long gone</span><span><i class="am al"></i>alert</span>
<span><i class="am free"></i>free</span></div>
<div class=amg id=amg role=group aria-label="The home network's 256 addresses; arrow keys move between them"></div>
<div class=amt id=amt aria-live=polite>Point at an address, or tab to the map and use the arrow keys.</div>
</details>
<div class=bar>
 <input id=q type=search placeholder="Search devices…" aria-label="Search devices">
 <label>Group <select id=gb>
  <option value="">(none)</option><option value="band">Band</option>
  <option value="category">Category</option><option value="Status">Status</option>
  <option value="signal">Signal</option></select></label>
 <span class=chip id=cw>Only weak</span>
 <span class=chip id=co>Only offline</span>
 <span class=chip id=cu>Only unnamed</span>
 <span class=chip id=cd>Hide defunct</span>
 <span class=chip id=cg title="unnamed devices seen for under a few days: visitors' phones">Hide guests</span>
 <span class=spacer></span>
 <button class=btn id=rst>Reset</button>
</div>
<div class=wrap><table><thead><tr id=hr></tr><tr class=f id=fr></tr></thead><tbody id=t></tbody></table></div>
<dialog id=hv><div id=hvb></div></dialog>
<script>
const WRITABLE=__WRITABLE__;
const COLS=[
 {k:'Status',l:'Status',t:'status'},
 {k:'IP',l:'IP',t:'ip'},
 {k:'Device',l:'Device',t:'text',g:d=>d.home_name||d.Device||d.Hostname||''},
 {k:'room',l:'Room',t:'enum'},
 {k:'category',l:'Category',t:'enum'},
 {k:'band',l:'Band',t:'enum'},
 {k:'signal',l:'Signal',t:'sig'},
 {k:'Vendor',l:'Vendor',t:'text'},
 {k:'MAC',l:'MAC',t:'mac'},
 {k:'Hostname',l:'Host',t:'text'},
 {k:'drops_7d',l:'Drops 7d',t:'num'},
 {k:'LastSeen',l:'Last seen',t:'text',g:d=>d.Status=='online'?'9999 now':(d.last_seen_at||d.LastSeen||'')},
 {k:'Source',l:'Source',t:'enum'},
];
const SIGORD={good:0,fair:1,weak:2,'~none':3};
const SIGLBL={good:'Good signal',fair:'Fair signal',weak:'Weak signal','~none':'Wired / no signal'};
const ST={q:'',group:'',sorts:[{k:'IP',dir:1}],filt:{},weak:false,off:false,unnamed:false,def:false,guest:false,collapsed:{},built:false};
let D=[];
const val=(d,c)=>c.g?c.g(d):(c.k==='signal'?d.rssi:d[c.k]);
const ipn=ip=>(''+ (ip||'')).split('.').reduce((a,p)=>a*256+(parseInt(p,10)||0),0);
function sig(d){if(d.rssi==null)return '<span class=dim>—</span>';
 const b={good:'▂▄▆',fair:'▂▄_',weak:'▂__'}[d.signal]||'';
 return `<span class=sig-${d.signal} title="${d.rssi} dBm">${b} ${d.rssi}<span style=font-size:11px> dBm</span></span>`}
function cmp1(a,b,c){
 if(c.t=='ip')return (!a.IP)-(!b.IP)||ipn(a.IP)-ipn(b.IP);
 if(c.t=='num')return (+val(a,c)||0)-(+val(b,c)||0);
 const x=(''+ (val(a,c)||'')).toLowerCase(),y=(''+ (val(b,c)||'')).toLowerCase();
 return x<y?-1:x>y?1:0}
function cmp(a,b){
 // gone devices sink below the live ones, unless sorting by status itself
 if(!ST.sorts.some(s=>s.k=='Status')){const z=(a.Status=='defunct')-(b.Status=='defunct');if(z)return z}
 for(const s of ST.sorts){const c=COLS.find(x=>x.k==s.k);
  if(c.t=='sig'){const x=a.rssi,y=b.rssi;
   if(x==null&&y==null){}else if(x==null)return 1;else if(y==null)return -1;
   else{const r=(x-y)*s.dir;if(r)return r}}
  else{const r=cmp1(a,b,c)*s.dir;if(r)return r}}
 return 0}
function gkey(d){if(ST.group=='signal')return d.signal||'~none';
 if(ST.group=='band')return d.band||'(none)';
 if(ST.group=='category')return d.category||'(uncategorized)';
 return d.Status||'(unknown)'}
function glbl(k){return ST.group=='signal'?(SIGLBL[k]||k):k}
function pass(d){
 if(ST.q&&!JSON.stringify(d).toLowerCase().includes(ST.q.toLowerCase()))return false;
 if(ST.weak&&d.signal!='weak')return false;
 if(ST.off&&d.Status!='offline')return false;
 if(ST.unnamed&&(''+ (d.Device||'')).trim())return false;
 if(ST.def&&d.Status=='defunct')return false;
 if(ST.guest&&d.guest)return false;
 for(const k in ST.filt){const fv=ST.filt[k];if(!fv)continue;const c=COLS.find(x=>x.k==k);
  if(c.t=='enum'||c.t=='status'){if((''+ (val(d,c)||''))!=fv)return false}
  else if(c.t=='sig'){const tgt=fv=='~none'?'':fv;if((d.signal||'')!=tgt)return false}
  else{if(!(''+ (val(d,c)||'')).toLowerCase().includes(fv.toLowerCase()))return false}}
 return true}
function seen(d){return d.Status=='online'?'now':seenAt(d.last_seen_at||d.LastSeen)}
function cell(d,c){
 if(c.t=='status')return statusDot(d.Status)+esc(d.Status)+(d.guest?' <span class=pill title="probably a visitor: unnamed and only seen for a few days">guest</span>':'')+(WRITABLE&&d.Status=='defunct'
  ?` <span class=forget title="forget this device: hide it everywhere until it shows up again" data-mac="${esc(d.MAC)}">forget</span>`:'');
 if(c.t=='sig')return sig(d);
 if(c.t=='mac')return `<span class=pill>${esc(d.MAC)}</span>`;
 if(c.k=='LastSeen')return `<span title="${esc(d.last_seen_at||d.LastSeen||'')}">${esc(seen(d))}</span>`;
 if(c.k=='Device'){
  // the Rooms board's name first (what every page calls it), the network's after it
  const nm=d.home_name||d.Device,base=nm?esc(nm):`<i>${esc(d.Hostname||'—')}</i>`,
   net=d.home_name&&d.Device&&d.home_name.toLowerCase()!=d.Device.toLowerCase()?
    ` <span class=nn title="its name on the network">${esc(d.Device)}</span>`:'';
  return base+net+(WRITABLE?` <span class=edit title="rename" data-mac="${esc(d.MAC)}">&#9998;</span>`:'')}
 if(c.k=='room')return d.room?esc(d.room):'<span class=dim>—</span>';
 return esc(val(d,c))}
function rowHtml(d,ev){
 const cls=[d.signal=='weak'?'weak':'',d.Status!='online'?'dim':'',ev?'ev':''].filter(Boolean).join(' ');
 return `<tr class="${cls}" data-mac="${esc(d.MAC)}" title="click for its history">`+COLS.map(c=>`<td>${cell(d,c)}</td>`).join('')+'</tr>'}
function renderHead(){
 hr.innerHTML=COLS.map(c=>{const i=ST.sorts.findIndex(s=>s.k==c.k);const s=ST.sorts[i];
  const ar=s?`<span class=ar>${s.dir>0?'▲':'▼'}</span>`:'';
  const pri=(i>=0&&ST.sorts.length>1)?`<span class=pri>${i+1}</span>`:'';
  return `<th data-k="${c.k}">${c.l}${ar}${pri}</th>`}).join('')}
function buildFilters(){
 fr.innerHTML=COLS.map(c=>['enum','status','sig'].includes(c.t)?`<th><select data-k=${c.k}></select></th>`
  :`<th><input data-k=${c.k} placeholder="filter"></th>`).join('');
 fr.querySelectorAll('[data-k]').forEach(el=>el.addEventListener('input',e=>{
  ST.filt[e.target.dataset.k]=e.target.value;renderBody()}))}
// The lists follow the devices: a new room or vendor shows up in them.
function syncFilters(){
 const distinct=k=>[...new Set(D.map(d=>''+ (d[k]||'')).filter(Boolean))].sort();
 for(const c of COLS){const el=fr.querySelector(`select[data-k="${c.k}"]`);if(!el)continue;
  const vals=c.t=='status'?['online','offline','defunct']:c.t=='sig'?['good','fair','weak','~none']:distinct(c.k);
  const got=fillSelect(el,[['','all'],...vals.map(v=>[v,v=='~none'?'(none)':v])],ST.filt[c.k]||'');
  if(got!=(ST.filt[c.k]||''))ST.filt[c.k]=got}}
function renderBody(){
 let rows=D.filter(pass).sort(cmp);
 let html='',n=0;
 if(!ST.group){html=rows.map((d)=>rowHtml(d,(n++)%2==1)).join('')}
 else{const groups={};rows.forEach(d=>{const k=gkey(d);(groups[k]=groups[k]||[]).push(d)});
  const keys=Object.keys(groups).sort((a,b)=>ST.group=='signal'?(SIGORD[a]-SIGORD[b]):(a<b?-1:1));
  for(const k of keys){const g=groups[k];const on=g.filter(d=>d.Status=='online').length;
   const rs=g.map(d=>d.rssi).filter(v=>v!=null);
   const avg=rs.length?Math.round(rs.reduce((a,v)=>a+v,0)/rs.length):null;
   const cid=ST.group+':'+k;const col=ST.collapsed[cid];
   const roll=`<span class=roll>${g.length} device${g.length!=1?'s':''} · ${on} online`+
     (avg!=null?` · avg ${avg} dBm`:'')+`</span>`;
   html+=`<tr class=grp data-cid="${esc(cid)}"><td colspan=${COLS.length}>`+
     `<span class=caret>${col?'▸':'▾'}</span>${esc(glbl(k))}${roll}</td></tr>`;
   if(!col){n=0;html+=g.map(d=>rowHtml(d,(n++)%2==1)).join('')}}}
 t.innerHTML=html||`<tr><td colspan=${COLS.length} style=color:var(--faint);padding:12px>no devices match</td></tr>`;
 t.querySelectorAll('.edit[data-mac]').forEach(s=>s.onclick=e=>{e.stopPropagation();rename(s.dataset.mac)});
 t.querySelectorAll('.forget[data-mac]').forEach(s=>s.onclick=e=>{e.stopPropagation();forget(s.dataset.mac)});
 t.querySelectorAll('tr[data-mac]').forEach(r=>r.onclick=()=>{
  if(!getSelection().toString())showDevice(r.dataset.mac)});
 t.querySelectorAll('tr.grp').forEach(r=>r.onclick=()=>{
  const id=r.dataset.cid;ST.collapsed[id]=!ST.collapsed[id];renderBody()});
 shown.textContent=rows.length}
function render(){renderHead();renderBody()}
let shownTotal={total:0,online:0,unnamed:0};const shown={set textContent(v){upSum(v)}};
function upSum(v){sum.innerHTML=`<b>${v}</b> shown · ${shownTotal.total} total · `+
  `${shownTotal.online} online · <span id=unn style="cursor:pointer;text-decoration:underline dotted" `+
  `title="filter to unnamed">${shownTotal.unnamed} unnamed</span>`+
  (shownTotal.guests?` (${shownTotal.guests} guests)`:'')+
  (shownTotal.agent_last_sync?` · <span title="this copy is kept in step by the Pi">`+
   `synced from the Pi ${esc(shownTotal.agent_last_sync.replace('T',' '))}</span>`:'');
 const u=document.getElementById('unn');if(u)u.onclick=()=>tog('unnamed')}
function tog(f){ST[f]=!ST[f];({weak:cw,off:co,unnamed:cu,def:cd,guest:cg})[f].classList.toggle('on',ST[f]);renderBody()}
async function rename(mac){const d=D.find(x=>x.MAC==mac);if(!d)return;
 const name=prompt('Device name for '+mac+' (blank to clear):',d.home_name||d.Device||'');
 if(name==null||name===(d.home_name||d.Device||''))return;
 if(await attempt('Rename failed','/api/name',{mac,name}))await load()}
async function forget(mac){const d=D.find(x=>x.MAC==mac);if(!d)return;
 const label=d.Device||d.Hostname||mac;
 if(!confirm(`Forget '${label}' (${mac})?\n\nIt is hidden from every page and report. If it ever shows up on the network again it comes back, with its name.`))return;
 if(!await attempt('Forget failed','/api/forget',{mac}))return;
 D=D.filter(x=>x!==d);shownTotal.total=Math.max(0,shownTotal.total-1);renderBody()}
function reset(){ST.q='';ST.group='';ST.sorts=[{k:'IP',dir:1}];ST.filt={};ST.weak=ST.off=ST.unnamed=ST.def=ST.guest=false;
 ST.collapsed={};q.value='';gb.value='';[cw,co,cu,cd,cg].forEach(c=>c.classList.remove('on'));
 fr.querySelectorAll('[data-k]').forEach(el=>el.value='');render()}
hr.addEventListener('click',e=>{const th=e.target.closest('th');if(!th)return;const k=th.dataset.k;
 const cur=ST.sorts.find(s=>s.k==k);
 if(e.shiftKey){if(cur)cur.dir*=-1;else ST.sorts.push({k,dir:1})}
 else{if(ST.sorts.length==1&&cur)cur.dir*=-1;else ST.sorts=[{k,dir:1}]}render()});
q.addEventListener('input',()=>{ST.q=q.value;renderBody()});
gb.addEventListener('change',()=>{ST.group=gb.value;renderBody()});
cw.onclick=()=>tog('weak');co.onclick=()=>tog('off');cu.onclick=()=>tog('unnamed');cd.onclick=()=>tog('def');cg.onclick=()=>tog('guest');rst.onclick=reset;
__HISTJS__
// ---- unreliable this week: devices (not phones, which sleep) that keep dropping off ----
const FLAKY=__FLAKY__;
function renderFlaky(){
 const f=D.filter(d=>d.drops_7d>=FLAKY&&d.category!='Phone / Tablet'&&!d.guest&&d.Device)
  .sort((a,b)=>b.drops_7d-a.drops_7d).slice(0,8);
 if(!f.length){flaky.hidden=true;return}
 const open=flaky.querySelector('details')?.open;
 flaky.innerHTML=`<details${open?' open':''}><summary><b>${f.length}</b> unreliable this week: `+
  esc(f.slice(0,3).map(d=>`${d.Device} (${d.drops_7d}×)`).join(', '))+(f.length>3?'…':'')+`</summary>`+
  f.map(d=>`<div class=pg data-mac="${esc(d.MAC)}" style=cursor:pointer><span>${esc(d.Device)} `+
   `<span class=pm>${esc(d.MAC)} · ${esc(d.band||d.Link||'')}${d.rssi!=null?' · '+d.rssi+' dBm':''}</span></span>`+
   `<span class=why>dropped off ${d.drops_7d} times in 7 days${d.signal=='weak'?'; weak signal':''}</span></div>`).join('')+
  `<div class=why style="padding-top:6px">A device that drops off a lot usually has weak Wi-Fi where it sits, or a power-saving setting; click one for its timeline.</div></details>`;
 flaky.hidden=false;
 flaky.querySelectorAll('[data-mac]').forEach(el=>el.onclick=()=>showDevice(el.dataset.mac))}
// ---- MACs that look like one device (wired + Wi-Fi, or a new private address) ----
const PKEY='netinv.pairs.dismissed';
function dismissed(){try{return JSON.parse(localStorage.getItem(PKEY)||'[]')}catch(e){return []}}
const psig=p=>p.macs.slice().sort().join(',');
async function loadPairs(){let P;try{P=await getJSON('api/pairs')}catch(e){return}
 const no=dismissed();P=P.filter(p=>!no.includes(psig(p)));
 if(!P.length){pairs.hidden=true;return}
 const open=pairs.querySelector('details')?.open;
 pairs.innerHTML=`<details${open?' open':''}><summary><b>${P.length}</b> possible match${P.length>1?'es':''}: `+
  `devices that look like one device on two connections or addresses (review)</summary>`+P.map((p,i)=>p.kind=='carried'?
  `<div class=pg data-i=${i}><span>${esc(p.name)} <span class=pm>${esc(p.macs[0])}${p.rows[0].IP?' · '+esc(p.rows[0].IP):''}</span></span>`+
  `<span class=why>a new private address got this name because it sent the same network name “${esc(p.host)}” `+
  `as ${esc(p.from)}; anything can send that name, so confirm it's really this device</span>`+
  (WRITABLE?`<button class=btn data-act=confirm>Confirm</button><button class=btn data-act=undo>Undo</button>`:'')+`</div>`:
  `<div class=pg data-i=${i}><span>${p.rows.map(r=>`${esc(r.Device||r.Hostname||'(unnamed)')} `+
   `<span class=pm>${esc(r.MAC)} · ${esc(r.link||'link unknown')}${r.IP?' · '+esc(r.IP):''}</span>`).join(' &nbsp;+&nbsp; ')}</span>`+
  `<span class=why>both report the network name “${esc(p.host)}” (${esc(p.confidence)})</span>`+
  (WRITABLE?`<input value="${esc(p.name)}" maxlength=64 aria-label="name for the linked device">`+
   `<button class=btn data-act=link>Link as one device</button>`:'')+
  `<button class=btn data-act=no title="${WRITABLE?'hide this suggestion for everyone':'hide this suggestion in this browser'}">Not the same</button></div>`).join('')+`</details>`;
 pairs.hidden=false;
 pairs.querySelectorAll('.pg').forEach(el=>{const p=P[+el.dataset.i];
  if(p.kind=='carried'){el.querySelectorAll('[data-act=confirm],[data-act=undo]').forEach(b=>b.onclick=async()=>{
    b.disabled=true;
    if(!await attempt('Failed','/api/carried',{mac:p.macs[0],action:b.dataset.act})){b.disabled=false;return}
    await load();loadPairs()});return}
  el.querySelector('[data-act=no]').onclick=async()=>{
   if(WRITABLE){if(!await attempt('Failed','/api/pair-dismiss',{macs:p.macs}))return}
   else{try{localStorage.setItem(PKEY,JSON.stringify([...dismissed(),psig(p)]))}catch(e){}}
   loadPairs()};
  const b=el.querySelector('[data-act=link]');if(!b)return;
  b.onclick=async()=>{const name=el.querySelector('input').value.trim();if(!name)return;
   b.disabled=true;
   if(!await attempt('Link failed','/api/name',{macs:p.macs,name})){b.disabled=false;return}
   await load();loadPairs()}})}
function showDevice(mac){const d=D.find(x=>x.MAC==mac)||{};
 showHistory({title:d.home_name||d.Device||d.Hostname||mac,status:d.Status,device:d.Device||'',board:d.Device||'mac:'+mac,
  meta:[d.home_name&&d.Device&&d.home_name!=d.Device?'on the network: '+d.Device:'',d.room,d.MAC,d.IP,d.Vendor,d.category].filter(Boolean),macs:[mac]})}
const onDeviceChange=()=>load();
// ---- the address map: the home /24 at a glance ----
let ALERTS=new Set();
function renderMap(){
 const el=document.getElementById('amap');if(!el)return;
 const oct=ip=>{const p=(''+(ip||'')).split('.');return p.length==4&&p.every(x=>/^[0-9]{1,3}$/.test(x))?p:null};
 const pre={};for(const d of D){const p=oct(d.IP);if(p&&d.Status=='online'){const k=p.slice(0,3).join('.');pre[k]=(pre[k]||0)+1}}
 const prefix=Object.keys(pre).sort((a,b)=>pre[b]-pre[a])[0];
 if(!prefix){el.hidden=true;return}
 el.hidden=false;
 const by={},rank={online:0,offline:1,defunct:2};
 for(const d of D){const p=oct(d.IP);if(!p||p.slice(0,3).join('.')!=prefix)continue;
  const n=+p[3];if(n>255)continue;const cur=by[n];if(!cur||(rank[d.Status]??3)<(rank[cur.Status]??3))by[n]=d}
 const used=Object.keys(by).filter(n=>n>0&&n<255).length;
 document.getElementById('ams').textContent=`${prefix}.0/24 · ${used} of 254 in use`;
 const g=document.getElementById('amg'),tip=document.getElementById('amt');
 const label=n=>{const d=by[n];
  if(n==0)return `${prefix}.0: the network itself`;
  if(n==255)return `${prefix}.255: broadcast`;
  if(!d)return `${prefix}.${n}: free`;
  const nm=d.Device||d.Hostname||d.Vendor||d.MAC;
  return `${prefix}.${n}: ${nm} · ${d.Status=='online'?'online':d.Status=='defunct'?'long gone, last seen '+seen(d):'offline, last seen '+seen(d)}`+
   (d.Device?'':' · unnamed')+(ALERTS.has(d.MAC)?' · has an alert':'')};
 const cells=[];
 for(let n=0;n<256;n++){const d=by[n],b=document.createElement('button');b.type='button';
  b.className=(n==0||n==255)?'edge':!d?'free':d.Status=='online'?(d.Device?'on':'un'):d.Status=='defunct'?'gone':'off';
  if(d&&ALERTS.has(d.MAC))b.classList.add('al');
  b.tabIndex=n==1?0:-1;b.setAttribute('aria-label',label(n));b.title=label(n);
  if(d){b.dataset.mac=d.MAC;b.onclick=()=>showDevice(d.MAC)}
  b.onmouseenter=b.onfocus=()=>{tip.textContent=label(n)};
  cells.push(b)}
 g.replaceChildren(...cells);
 g.onkeydown=e=>{const i=cells.indexOf(document.activeElement);if(i<0)return;
  const cols=getComputedStyle(g).gridTemplateColumns.split(' ').length;
  const step={ArrowRight:1,ArrowLeft:-1,ArrowDown:cols,ArrowUp:-cols,Home:-i,End:255-i}[e.key];
  if(step===undefined)return;e.preventDefault();const j=Math.max(0,Math.min(255,i+step));
  cells[i].tabIndex=-1;cells[j].tabIndex=0;cells[j].focus()};
 try{if(!el.dataset.init){el.dataset.init=1;el.open=localStorage.getItem('netinv.amap')=='1';
  el.addEventListener('toggle',()=>{try{localStorage.setItem('netinv.amap',el.open?'1':'0')}catch(e){}})}}catch(e){}}
const load=live(async last=>{
 const [d,t,al]=await Promise.all([getJSON('api/devices'),getJSON('api/summary'),getJSON('api/alerts').catch(()=>null)]);
 if(!last())return;D=d;shownTotal=t;if(al)ALERTS=new Set(al.map(a=>a.mac));
 if(!ST.built){buildFilters();ST.built=true}syncFilters();render();renderFlaky();renderMap()});
load().then(()=>{const m=(new URLSearchParams(location.search).get('device')||'').toUpperCase();
 if(m&&D.some(x=>x.MAC==m))showDevice(m)});
poll(load,15000);loadPairs()</script>"""


# People: who's home, from their phones and watches (people.py).
_PEOPLE_PAGE = """<!doctype html><meta charset=utf-8><title>netinventory people</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box}
#sum{color:var(--muted);margin:.2rem 0 .8rem}
.people{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,26rem),1fr));gap:12px}
.pc{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.pc h2{font-size:1.05rem;margin:0;display:flex;align-items:center;gap:8px}
.pc .st{font-size:13px;font-weight:600;padding:1px 9px;border-radius:10px}
.pc .st.home{background:rgba(52,211,153,.15);color:var(--good)}
.pc .st.away{background:rgba(100,116,139,.2);color:var(--muted)}
.pc .since{color:var(--muted);font-size:12.5px;margin:4px 0 10px}
.pc ul{list-style:none;padding:0;margin:0 0 10px}
.pc li{display:flex;gap:8px;align-items:center;padding:4px 0;border-top:1px solid var(--line);cursor:pointer}
.pc li .n{flex:1}.pc li .w{color:var(--muted);font-size:12px}
.pc li label{font-size:11.5px;color:var(--muted);cursor:pointer;display:flex;gap:3px;align-items:center}
.pc li .x{border:0;background:none;color:var(--faint);cursor:pointer;font-size:15px}.pc li .x:hover{color:var(--weak)}
.pc .add{display:flex;gap:6px;margin-top:6px}.pc .add select{flex:1;min-width:0}
.pc h3{font-size:.8rem;color:var(--muted);margin:10px 0 4px;font-weight:600}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;flex:none}
.newp{display:flex;gap:6px;margin:0 0 12px;flex-wrap:wrap}
.newp input,.newp select,.pc select{padding:4px 8px;border-radius:6px}
.btn{border:1px solid var(--line);border-radius:6px;padding:4px 10px;cursor:pointer}
.none{color:var(--muted)}
__HISTCSS__
__THEME__</style>
<h1>People</h1><div id=sum>loading…</div>
<p class=ro id=ro hidden>Read-only: start with <code>netinv serve --allow-write</code> to assign devices.</p>
<form class=newp id=newp hidden><input id=np placeholder="person's name" maxlength=40>
 <select id=nd></select><button class="btn pri" type=submit>Add person</button></form>
<div class=people id=pp></div>
<dialog id=hv><div id=hvb></div></dialog>
<script>
const WRITABLE=__WRITABLE__;
__HISTJS__
let P=[],DEV=[];
function free(){const owned=new Set(P.flatMap(p=>p.devices.map(d=>d.device)));
 const named=[...new Set(DEV.filter(d=>d.Device).map(d=>d.Device))].filter(n=>!owned.has(n));
 const phone=n=>/phone|watch|pixel|galaxy|ipad/i.test(n)?0:1;
 return named.sort((a,b)=>phone(a)-phone(b)||a.localeCompare(b))}
function opts(){return '<option value="">pick a device…</option>'+free().map(n=>`<option>${esc(n)}</option>`).join('')}
function card(p,i){
 const st=!p.tracked?'<span class="st away">not tracked</span>':
  `<span class="st ${p.home?'home':'away'}">${p.home?'Home':'Away'}</span>`;
 const since=!p.tracked?'Mark a phone or watch "counts" to see when they come and go.':
  p.since?(p.home?'arrived ':'left ')+seenAt(p.since):'not seen in the last '+p.days+' days';
 const devs=p.devices.map((d,j)=>`<li data-i=${i} data-j=${j}>${statusDot(d.status)}`+
  `<span class=n>${esc(d.device)}</span><span class=w>${d.status=='online'?'now':esc(seenAt(d.last_seen_at))}</span>`+
  (WRITABLE?`<label title="counts for home / away"><input type=checkbox data-act=presence ${d.presence?'checked':''}>counts</label>`+
   `<button class=x data-act=unassign title="not theirs">×</button>`:(d.presence?'<span class=w>· counts</span>':''))+`</li>`).join('');
 return `<div class=pc><h2>${esc(p.person)} ${st}</h2><div class=since>${esc(since)}</div><ul>${devs}</ul>`+
  (WRITABLE?`<div class=add><select data-i=${i}>${opts()}</select><button class=btn data-act=assign data-i=${i}>Add device</button></div>`:'')+
  (p.tracked?`<h3>At home, last ${p.days} days</h3>${timeline(p)}`:'')+`</div>`}
function render(){
 const tracked=P.filter(p=>p.tracked),home=tracked.filter(p=>p.home).map(p=>p.person);
 sum.textContent=!P.length?'No people yet.'+(WRITABLE?' Add someone and the devices they carry.':'')
  :home.length?`Home now: ${home.join(', ')}`:`Nobody tracked is home`+(tracked.length?'':' (no phone or watch counts yet)');
 pp.innerHTML=P.map(card).join('')||'<div class=none>People appear here once their devices are assigned.</div>';
 if(WRITABLE){newp.hidden=false;nd.innerHTML=opts()}else ro.hidden=false}
async function edit(body){if(await attempt('Failed','/api/person',body))await load()}
pp.addEventListener('click',e=>{const a=e.target.closest('[data-act]');
 if(a&&a.dataset.act=='assign'){const sel=pp.querySelector(`select[data-i="${a.dataset.i}"]`);
  if(sel.value)edit({action:'assign',person:P[+a.dataset.i].person,device:sel.value});return}
 const li=e.target.closest('li');if(!li)return;const d=P[+li.dataset.i].devices[+li.dataset.j];
 if(a&&a.dataset.act=='unassign'){edit({action:'unassign',device:d.device});return}
 if(a&&a.dataset.act=='presence'){edit({action:'presence',device:d.device,on:a.checked});return}
 if(e.target.closest('label'))return;
 showHistory({title:d.device,status:d.status,device:d.device,board:d.device,meta:[P[+li.dataset.i].person,d.category],macs:d.macs,
  nomac:'This device has no network address recorded, so there is no history.'})});
newp.addEventListener('submit',e=>{e.preventDefault();if(np.value.trim()&&nd.value)
 edit({action:'assign',person:np.value.trim(),device:nd.value}).then(()=>{np.value=''})});
hv.addEventListener('click',e=>{if(e.target===hv)hv.close()});
const onDeviceChange=()=>load();
const load=live(async last=>{const got=await Promise.all([getJSON('api/people'),getJSON('api/devices')]);
 if(last()){[P,DEV]=got;render()}});
load();poll(load,60000)</script>"""


_STATUS_PAGE = """<!doctype html><meta charset=utf-8><title>netinventory status</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box}
#sum{color:var(--muted);margin:.2rem 0 .8rem}#sum.bad{color:var(--weak);font-weight:600}
.bar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:0 0 12px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,30rem),1fr));gap:12px;align-items:start}
.card{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:10px 14px}
.card h2{font-size:1rem;margin:2px 0 6px}
.src{display:grid;grid-template-columns:auto 1fr auto;gap:2px 10px;align-items:start;padding:7px 0;border-top:1px solid var(--line)}
.src:first-of-type{border-top:0}
.src .lb{font-weight:600}.src .ln{grid-column:2;font-size:13px;color:var(--muted)}
.src .ms{grid-column:2/4;font-size:12.5px;color:var(--muted);overflow-wrap:anywhere}
.src.failing .ms{color:var(--weak)}.src.failing .ln{color:var(--weak)}.src.idle .ln{color:var(--fair)}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-top:6px}
.ok .dot{background:var(--good)}.failing .dot{background:var(--weak)}.idle .dot{background:var(--fair)}
.paused .dot,.off .dot{background:var(--muted)}.src.paused,.src.off{opacity:.75}
.btn{border:1px solid var(--line);border-radius:6px;padding:3px 10px;cursor:pointer;font-size:13px;white-space:nowrap}
.btn[disabled]{opacity:.55;cursor:default}
.wait{font-size:12px;color:var(--fair)}
.big{font-size:1.4rem;font-weight:700}.up{color:var(--good)}.down{color:var(--weak)}
.mut{color:var(--muted);font-size:13px}
table{border-collapse:collapse;width:100%;font-size:13px}td,th{text-align:left;padding:3px 8px 3px 0;border-top:1px solid var(--line)}
th{color:var(--muted);font-weight:600}
.sp{display:flex;align-items:flex-end;gap:2px;height:48px;margin:6px 0}
.sp i{flex:1;background:var(--accent,#38bdf8);border-radius:2px 2px 0 0;min-height:2px;opacity:.8}
code{font-size:12.5px}
details summary{cursor:pointer;color:var(--muted)}
__THEME__</style>
<h1>Status</h1><div id=sum>loading…</div>
<div class=bar id=bar></div>
<div class=grid id=grid></div>
<script>
const WRITABLE=__WRITABLE__;
let S=null,busy={};
const GROUPS=[['network','Home network'],['cloud','Integrations'],['people','Presence (for People)'],['system','System']];
const when=s=>s?seenAt(s):'never';
function line(h){
 if(h.state=='off')return 'Turned off on the Sources page';
 if(h.state=='paused')return 'Paused on the Sources page';
 if(h.state=='failing')return 'Failing since '+when(h.failing_since)+(h.last_ok?' · last worked '+when(h.last_ok):'');
 if(h.state=='idle')return 'No news since '+when(h.last_try)+': what it shows is out of date';
 return 'Working · checked '+when(h.last_try)+(h.count!=null&&h.kind!='system'?' · '+h.count+' found':'')}
function row(h){
 const b=!WRITABLE||!h.refreshable?'':busy[h.source]?'<span class=wait>checking…</span>'
  :h.pending?'<span class=wait title="the Mac picks it up at its next sync">asked '+esc(when(h.pending))+'</span>'
  :`<button class=btn data-src="${esc(h.source)}">Check now</button>`;
 const msg=h.message&&(h.state!='ok'||h.kind!='cloud')?`<div class=ms>${esc(h.message)}</div>`:'';
 return `<div class="src ${h.state}"><span class=dot></span><span class=lb>${esc(h.label)}</span>${b}`+
  `<div class=ln>${esc(line(h))}</div>${msg}</div>`}
function internet(I){
 if(!I.known)return '<div class=mut>Not checked yet: the Mac checks it on every scan.</div>';
 const sp=I.speed||[],mx=Math.max(1,...sp.map(s=>s[1]));
 return `<div class="big ${I.up?'up':'down'}">${I.up?'Up':'Down'}</div>`+
  `<div class=mut>since ${esc(when(I.since))} · checked ${esc(when(I.checked))}</div>`+
  `<p>${I.uptime_pct}% up over ${I.days} days`+(I.down_minutes?` · down ${I.down_minutes} min in all`:'')+`</p>`+
  (I.outages.length?'<table><tr><th>Outage</th><th>Lasted</th></tr>'+I.outages.slice(0,12).map(o=>
   `<tr><td title="${esc(o.start)}">${esc(seenAt(o.start.slice(0,19)))}</td><td>${o.end?o.minutes+' min':'still down'}</td></tr>`).join('')+'</table>'
   :'<div class=mut>No outages in that time.</div>')+
  (sp.length?`<p style="margin:10px 0 0">Download speed: <b>${I.speed_last[1]} Mbit/s</b> <span class=mut>(${esc(when(I.speed_last[0]))})</span></p>`+
   `<div class=sp title="each bar is one test">${sp.slice(-60).map(s=>`<i style="height:${Math.round(s[1]*100/mx)}%" title="${esc(s[0].replace('T',' ').slice(0,16))}: ${s[1]} Mbit/s"></i>`).join('')}</div>`
   :'<div class=mut>No speed test yet (every 6 hours).</div>')}
function copies(){
 const code=S.sources.find(s=>s.source=='code');
 return `<p>This copy runs <code>${esc(S.version||'unknown')}</code>.</p>`+
  (code?`<p class=mut>The Mac that scans: ${esc(code.message||'')}</p>`:'')+
  (S.agent_last_sync?`<p class=mut>Last update from the Pi: ${esc(when(S.agent_last_sync))}</p>`:'')+
  `<p class=mut>${S.runs_here?'Checks run on this machine.':'Check now and Refresh all are passed to the Mac that scans; it picks them up at its next sync (every 15 minutes or so).'}</p>`}
function backups(){
 const B=S.backups||[];
 if(!B.length)return '<div class=mut>No backups on this copy. The Mac and the Pi each keep one a day.</div>';
 return `<table><tr><th>Day</th><th>Size</th></tr>${B.slice(0,10).map(b=>`<tr><td>${esc(b.date)}</td><td>${Math.round(b.bytes/1024)} KB</td></tr>`).join('')}</table>`+
  `<p class=mut>${B.length} kept. To put one back, on this machine: <code>netinv restore ${esc(B[0].date)}</code> (add file names to restore only those).</p>`}
function render(){
 const bad=S.sources.filter(s=>s.state=='failing'||s.state=='idle');
 sum.className=bad.length?'bad':'';
 const off=S.sources.length-bad.length-S.sources.filter(s=>s.state=='ok').length;
 sum.innerHTML=esc(bad.length?bad.length+' need attention: '+bad.map(s=>s.label).join(', '):`All ${S.sources.length-off} sources working`)+
  (off?` <span class=mut>(${off} off or paused)</span>`:'')+' <span class=mut>· <a href="sources">turn sources on or off, set them up</a></span>';
 bar.innerHTML=WRITABLE?(S.pending_all?`<span class=wait>Refresh all asked ${esc(when(S.pending_all))}</span>`
  :'<button class=btn id=all title="reads every integration now, batteries included">Refresh all</button>'):'';
 let h='';
 for(const [k,t] of GROUPS){const L=S.sources.filter(s=>s.kind==k);
  if(k=='cloud'&&S.unused.length)L.push(null);
  if(!L.length)continue;
  h+=`<div class=card><h2>${t}</h2>${L.filter(Boolean).map(row).join('')}`+
   (k=='cloud'&&S.unused.length?`<details><summary>Not set up (${S.unused.length})</summary><p class=mut>`+
    S.unused.map(u=>esc(u.label)).join(', ')+'. <a href="sources">Set them up on the Sources page</a>.</p></details>':'')+'</div>'}
 h+=`<div class=card><h2>Internet</h2>${internet(S.internet)}</div>`;
 h+=`<div class=card><h2>Copies</h2>${copies()}</div>`;
 h+=`<div class=card><h2>Backups</h2>${backups()}</div>`;
 grid.innerHTML=h}
async function check(src){busy[src]=1;render();
 await attempt('Failed','/api/refresh',{source:src});
 delete busy[src];await load()}
document.addEventListener('click',e=>{const b=e.target.closest('[data-src]');if(b){check(b.dataset.src);return}
 if(e.target.id=='all')check('*')});
const load=live(async last=>{const got=await getJSON('api/status');if(last()){S=got;render()}});
load();poll(load,30000)</script>"""



# Data sources: turn each on or off, pause it for a while, note why, check it
# now; on the Mac that scans, set up, edit or delete its account (Keychain).
_SOURCES_PAGE = """<!doctype html><meta charset=utf-8><title>netinventory sources</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box}
#sum{color:var(--muted);margin:.2rem 0 .8rem}
.bar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:0 0 12px}
.bar input{padding:5px 8px;font:13px system-ui;border:1px solid var(--line);border-radius:6px;background:var(--surface);color:var(--text);width:16rem;max-width:100%}
.seg{display:inline-flex;flex-wrap:wrap}.seg .btn{border-radius:0}.seg .btn:first-child{border-radius:6px 0 0 6px}
.seg .btn:last-child{border-radius:0 6px 6px 0}.seg .btn+.btn{border-left:none}.seg .btn.on{background:var(--surface-2);color:var(--accent)}
.note{background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:8px 12px;margin:0 0 12px;color:var(--muted);font-size:13px}
h2{font-size:1rem;margin:16px 0 8px}
.nodes{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,15rem),1fr));gap:8px;margin:0 0 6px}
.node{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:8px 12px;font-size:12.5px;color:var(--muted)}
.node b{color:var(--text);font-size:13.5px}.node.me{border-color:var(--accent)}
.node .ok{color:var(--good)}.node .no{color:var(--fair)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,24rem),1fr));gap:10px;align-items:start}
.card{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:10px 14px;display:flex;flex-direction:column;gap:6px}
.card.off,.card.paused{opacity:.78}
.hd{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.hd .lb{font-weight:600;flex:1}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;flex:none;background:var(--faint,#888)}
.ok>.hd .dot{background:var(--good)}.failing>.hd .dot{background:var(--weak)}.idle>.hd .dot{background:var(--fair)}
.pill{font-size:11.5px;border-radius:9px;padding:1px 8px;background:var(--surface-2);color:var(--muted);white-space:nowrap}
.pill.on{color:var(--good)}.pill.paused{color:var(--fair)}.pill.off{color:var(--weak)}.pill.need{color:var(--fair)}
.ab{font-size:12.5px;color:var(--muted)}
.ro{font-size:12.5px;display:flex;gap:6px;align-items:center;flex-wrap:wrap}
.ro .why{color:var(--fair)}
.hl{font-size:12.5px}.hl.failing{color:var(--weak)}.hl.idle{color:var(--fair)}
.ms{font-size:12px;color:var(--weak);overflow-wrap:anywhere}
.nt{font-size:12.5px;font-style:italic;color:var(--muted)}
.acts{display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:2px}
.btn{border:1px solid var(--line);border-radius:6px;padding:3px 10px;cursor:pointer;font:13px system-ui;white-space:nowrap;background:var(--surface);color:inherit}
.btn:hover{border-color:var(--accent)}.btn.pri{background:var(--accent);color:var(--surface);border-color:var(--accent)}
.btn.del{color:var(--weak)}.btn[disabled]{opacity:.55;cursor:default}
.wait{font-size:12px;color:var(--fair)}
select.btn{padding:3px 6px;max-width:100%}
dialog{background:var(--surface);color:var(--text);border:1px solid var(--line);border-radius:10px;padding:16px 18px;width:min(32rem,calc(100vw - 32px))}
dialog::backdrop{background:rgba(2,6,14,.6)}
dialog h3{margin:0 0 4px;font-size:1.05rem}
dialog label{display:block;font-size:12.5px;color:var(--muted);margin:10px 0 3px}
dialog input{width:100%;padding:6px 8px;font:13px system-ui;border:1px solid var(--line);border-radius:6px;background:var(--surface-2);color:var(--text)}
dialog .row{display:flex;gap:8px;justify-content:flex-end;margin-top:14px;flex-wrap:wrap}
#dmsg{font-size:12.5px;margin-top:8px;overflow-wrap:anywhere}#dmsg.bad{color:var(--weak)}#dmsg.good{color:var(--good)}
code{font-size:12.5px}
details.help{background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:6px 12px;margin:0 0 12px;font-size:13px}
details.help summary{cursor:pointer;color:var(--accent)}details.help ul{margin:6px 0;padding-left:18px;color:var(--muted)}details.help li{margin:3px 0}
__THEME__</style>
<h1>Sources</h1><div id=sum>loading…</div>
<div id=hint></div>
<details class=help><summary>How sources work</summary><ul>
<li><b>A source</b> is somewhere netinventory learns about your devices: the network scan, the gateway, Bluetooth, or a cloud account (Tuya, Blink, Home Assistant…).</li>
<li><b>Runs on</b> picks the copy that reads it: <b>the Mac</b> (it scans the network), <b>the Pi</b> (always on, at home) or <b>the website</b> (net.aspl.net, in the cloud). Only copies able to run a source are offered; the others say why (not on the home network, a library missing).</li>
<li><b>Accounts</b> are kept on the copy that runs the source and never sync. On net.aspl.net an editor sets up accounts for the website directly, and for the Pi through the Pi's own connection. Accounts for the Mac are set up on the Mac's own dashboard.</li>
<li><b>Turn off / Pause</b> stops a source for everyone; <b>Check now</b> reads it at once on the copy that runs it.</li>
<li>What a source finds on any copy reaches all of them within minutes, so this page, Status and the phone app show the same thing wherever you look.</li></ul></details>
<h2>Where sources run</h2><div class=nodes id=nodes></div>
<div class=bar style="margin-top:12px"><input id=q type=search placeholder="Search sources…" aria-label="Search sources">
<span class=seg id=show><button class="btn on" data-show=all>All</button><button class=btn data-show=on>On</button>
<button class=btn data-show=off>Off or paused</button><button class=btn data-show=new>Not set up</button></span></div>
<div id=list></div>
<dialog id=dlg><form method=dialog id=frm><h3 id=dt></h3><div class=ab id=dab></div><div id=dfields></div>
<div id=dmsg></div><div class=row><button class=btn value=cancel formnovalidate>Close</button>
<button class="btn pri" id=dsave value=save>Save and test</button></div></form></dialog>
<script>
const WRITABLE=__WRITABLE__;
let S=null,show='all',busy={},cur=null;
const when=s=>s?seenAt(s):'never';
const $=id=>document.getElementById(id);
const PAUSE={'1h':'1 hour','1d':'1 day','1w':'1 week'};
const SETUP={ready:'Set up',partial:'Partly set up',none:'Not set up',unknown:'Not heard from'};
const SHORT={scanner:'the Mac',hub:'the Pi',web:'the website'};
// The copy whose account this viewer can set for s: where it runs if they
// can store accounts there (this machine, or the website for editors), the
// Pi through the website's relay, else this copy (to prepare a move).
function acctTarget(s){
 if(S.can_credential&&s.runs_on==S.node)return S.node;
 if(S.can_relay&&s.runs_on=='hub')return 'hub';
 return S.can_credential?S.node:''}
const setupOn=(s,n)=>(s.where.find(x=>x.node==n)||{}).setup||'';
const fieldSet=(s,n,f)=>n==S.node?f.set:((s.fields_by_node||{})[n]||[]).includes(f.name);
function stateText(s){
 if(s.state=='off')return 'Off';
 if(s.state=='paused')return 'Paused until '+s.paused_until.replace('T',' ').slice(0,16);
 return 'On'}
function healthLine(s){
 const h=s.health;
 if(!h)return s.account&&s.setup!='ready'?'':'<div class=hl>Not read yet</div>';
 const t=h.state=='failing'?'Failing since '+when(h.failing_since)+(h.last_ok?' · last worked '+when(h.last_ok):'')
  :(h.state=='idle'?'No news since '+when(h.last_try):'Worked '+when(h.last_ok||h.last_try))
   +(h.count!=null?' · '+h.count+' found':'');
 return `<div class="hl ${h.state=='failing'||h.state=='idle'?h.state:''}">${esc(t)}</div>`+
  (h.state=='failing'&&h.message?`<div class=ms>${esc(h.message)}</div>`:'')}
function runsOn(s){
 const w=s.where.find(x=>x.node==s.runs_on)||{};
 const warn=!w.can?`<span class=why>${esc(w.why||'')}</span>`:s.account&&w.setup!='ready'?`<span class=why>its account isn't set up there</span>`:'';
 if(s.fixed||!WRITABLE)return `<div class=ro>${s.source=='email'?'Sent by':'Runs on'} <b>${esc(s.runs_on_label)}</b>${s.fixed?' <span class=ab>(part of the network scan)</span>':''} ${warn}</div>`;
 return `<div class=ro><label for="ro-${esc(s.source)}">${s.source=='email'?'Sent by':'Runs on'}</label><select class=btn id="ro-${esc(s.source)}" data-act=runs data-src="${esc(s.source)}">`+
  (s.source=='email'?`<option value=""${s.runs_on==''?' selected':''}>each copy sends its own</option>`:'')+
  s.where.map(x=>`<option value="${x.node}"${x.node==s.runs_on?' selected':''}${!x.can&&x.node!=s.runs_on?' disabled':''}>`+
   esc(x.label.replace(/^the /,''))+(x.can?(s.account?' · '+(SETUP[x.setup]||x.setup).toLowerCase():''):' · '+x.why)+'</option>').join('')+
  `</select> ${warn}</div>`}
function card(s){
 const hs=s.health?s.health.state:'';
 const dotc=s.state!='on'?'':hs=='failing'?'failing':hs=='idle'?'idle':hs?'ok':'';
 let a='';
 if(WRITABLE){
  a+=s.state=='off'?`<button class=btn data-act=on data-src="${esc(s.source)}">Turn on</button>`
   :`<button class=btn data-act=off data-src="${esc(s.source)}" title="stops it until someone turns it back on">Turn off</button>`;
  a+=s.state=='paused'?`<button class=btn data-act=resume data-src="${esc(s.source)}">Resume</button>`
   :s.state=='on'?`<select class=btn data-act=pause data-src="${esc(s.source)}" aria-label="Pause ${esc(s.label)}"><option value="">Pause…</option>`+
     S.pauses.map(p=>`<option value="${p}">for ${PAUSE[p]||p}</option>`).join('')+'</select>':'';
  a+=`<button class=btn data-act=note data-src="${esc(s.source)}">${s.note?'Edit note':'Add note'}</button>`;
  if(s.refreshable&&(!s.account||s.setup=='ready'||s.setup=='unknown'))
   a+=busy[s.source]?'<span class=wait>checking…</span>':s.pending?`<span class=wait>asked ${esc(when(s.pending))}</span>`
    :`<button class=btn data-act=check data-src="${esc(s.source)}">Check now</button>`;
  if(s.account){
   const tg=acctTarget(s),st=tg?setupOn(s,tg):'';
   a+=tg?`<button class=btn data-act=edit data-src="${esc(s.source)}">${st=='ready'?'Edit account':'Set up'} on ${SHORT[tg]}</button>`
    :`<button class=btn data-act=edit data-src="${esc(s.source)}">How to set up</button>`;
   if(S.can_copy&&s.setup_here=='ready')a+=`<button class=btn data-act=copy data-src="${esc(s.source)}" title="store this account on the Pi too, over the sync's ssh link">Copy to the Pi</button>`;
   if(tg&&st!='none'&&st!='unknown')a+=`<button class="btn del" data-act=delete data-src="${esc(s.source)}">Delete on ${SHORT[tg]}</button>`}}
 return `<div class="card ${s.state} ${dotc}"><div class=hd><span class=dot></span><span class=lb>${esc(s.label)}</span>`+
  (s.account?`<span class="pill ${s.setup=='ready'?'':'need'}" title="on ${esc(s.runs_on_label)}">${esc(SETUP[s.setup]||'')}</span>`:'')+
  `<span class="pill ${s.state}">${esc(stateText(s))}</span></div>`+
  `<div class=ab>${esc(s.about)}</div>`+runsOn(s)+(s.state=='on'?healthLine(s):'')+
  (s.relay?`<div class=hl>${s.relay.state=='waiting'?'Waiting for the Pi to collect the account '+(s.relay.op=='delete'?'deletion ':'')+'(sent '+esc(when(s.relay.at))+')':'The Pi collected the account '+esc(when(s.relay.at))}</div>`:'')+
  (s.note?`<div class=nt>“${esc(s.note)}”${s.by?' · '+esc(s.by):''}</div>`:'')+
  (a?`<div class=acts>${a}</div>`:'')+'</div>'}
function nodes(){
 const N=S.nodes||[];
 return ['scanner','hub','web'].map(n=>{const x=N.find(y=>y.node==n);
  const lbl={scanner:'The Mac',hub:'The Pi',web:'The website'}[n];
  if(!x)return `<div class=node><b>${lbl}</b><br>not heard from yet: it says what it can run once it runs this version</div>`;
  const miss=Object.entries(x.libs||{}).filter(([k,v])=>!v).map(([k])=>k);
  const runs=S.sources.filter(s=>s.runs_on==n&&s.state=='on').length;
  return `<div class="node${n==S.node?' me':''}"><b>${lbl}</b>${n==S.node?' · this copy':''}<br>`+
   `${runs} source${runs==1?'':'s'} run here · heard ${esc(when(x.at))}<br>`+
   `<span class=${x.lan?'ok':'no'}>${x.lan?'on the home network':'not on the home network'}</span>`+
   ` · <span class=${x.traffic?'ok':'no'}>${x.traffic?'can capture traffic':'no traffic capture'}</span>`+
   ` · <span class=${x.ble?'ok':'no'}>${x.ble?'Bluetooth':'no Bluetooth'}</span><br>`+
   (miss.length?`<span class=no>without ${esc(miss.join(', '))}</span>`:'<span class=ok>every library</span>')+
   (x.version?` · <code>${esc(x.version)}</code>`:'')+'</div>'}).join('')}
function render(){
 const q=$('q').value.trim().toLowerCase();
 const L=S.sources.filter(s=>(!q||(s.label+' '+s.source+' '+s.about).toLowerCase().includes(q))&&
  (show=='all'||(show=='on'&&s.state=='on')||(show=='off'&&s.state!='on')||(show=='new'&&s.account&&s.setup!='ready')));
 const off=S.sources.filter(s=>s.state!='on'),bad=S.sources.filter(s=>s.state=='on'&&s.health&&s.health.state=='failing');
 const ready=S.sources.filter(s=>!s.account||s.setup=='ready').length;
 $('sum').textContent=`${S.sources.length} sources · ${ready} ready · ${off.length} off or paused`+(bad.length?` · ${bad.length} failing`:'');
 $('hint').innerHTML=`<div class=note>`+(WRITABLE?'':'View only. ')+
  'Each source runs on one copy: pick it under Runs on. An account lives on the copy that runs the source and never syncs. '+
  (S.can_credential?`Accounts you set up here are stored on ${esc(S.node_label)}; secrets are never shown again.`
   :S.node=='hub'?'The Pi gets its accounts from the Mac (Copy to the Pi, on the Mac’s own dashboard).'
   :'Accounts are set up on the Mac’s own dashboard, or here by a signed-in editor for sources the website runs.')+
  (S.can_copy?' Copy to the Pi stores an account on the Pi too, over the sync’s ssh link.':'')+'</div>';
 $('nodes').innerHTML=nodes();
 const grp=(t,F)=>{const G=L.filter(F);return G.length?`<h2>${t}</h2><div class=grid>${G.map(card).join('')}</div>`:''};
 $('list').innerHTML=grp('Accounts',s=>s.account&&s.source!='gateway')+grp('Home network and devices',s=>!s.account||s.source=='gateway')||
  '<p class=ab>No source matches.</p>'}
async function act(src,what,val){
 const s=S.sources.find(x=>x.source==src);
 try{
  if(what=='on')await postJSON('/api/source-set',{source:src,enabled:true});
  else if(what=='off')await postJSON('/api/source-set',{source:src,enabled:false});
  else if(what=='resume')await postJSON('/api/source-set',{source:src,pause:''});
  else if(what=='pause'){if(!val)return;await postJSON('/api/source-set',{source:src,pause:val})}
  else if(what=='runs'){if(val==s.runs_on)return;
   const w=s.where.find(x=>x.node==val);
   if(s.account&&w&&w.setup!='ready'&&!confirm(`${s.label} has no account on ${w.label} yet. Move it there anyway? It fails until its account is set up there`+(val=='hub'?' (Copy to the Pi, on the Mac’s own dashboard).':val=='web'?' (Set up here, on the website).':'.')))return render();
   await postJSON('/api/source-set',{source:src,runs_on:val})}
  else if(what=='note'){const n=prompt('Note for '+s.label+' (why it is off, what to fix). Empty clears it.',s.note||'');
   if(n===null)return;await postJSON('/api/source-set',{source:src,note:n})}
  else if(what=='check'){busy[src]=1;render();try{await postJSON('/api/refresh',{source:src})}finally{delete busy[src]}}
  else if(what=='edit')return openDlg(s);
  else if(what=='copy'){
   if(!confirm(`Store ${s.label}'s account on the Pi too? It goes over the sync's ssh link into the Pi's owner-only credential file.`))return;
   await postJSON('/api/source-copy',{source:src});
   say(`Copied. The Pi shows it as set up within about 10 minutes, once its sources service reports in.`)}
  else if(what=='delete'){const tg=acctTarget(s);
   if(!confirm(`Delete ${s.label}'s account from ${SHORT[tg]}? The stored credentials are removed there and cannot be recovered; other copies keep theirs.`))return;
   await postJSON('/api/source-delete',{source:src,node:tg})}
 }catch(e){say(s.label+': '+e.message,true)}
 await load()}
function openDlg(s){
 const tg=acctTarget(s);cur=Object.assign({},s,{tgt:tg});
 $('dt').textContent=(tg&&setupOn(s,tg)=='ready'?'Edit ':'Set up ')+s.label+(tg?' on '+SHORT[tg]:'');$('dab').textContent=s.about;
 $('dmsg').textContent='';$('dmsg').className='';
 if(!tg){
  $('dfields').innerHTML=`<p class=ab>An account is stored on the copy that runs the source, and never syncs. ${esc(s.label)} runs on <b>${esc(s.runs_on_label)}</b>.</p><ul class=ab>`+
   `<li>The Mac: its own dashboard’s Sources page, or <code>netinv ${s.source=='gateway'?'set-router-password':'set-cloud '+esc(s.source)}</code></li>`+
   `<li>The Pi: on net.aspl.net (signed in as an editor) it's passed to the Pi; or set it up on the Mac and Copy to the Pi</li><li>The website: on net.aspl.net, signed in as an editor</li></ul>`+
   (s.fields.length?'<p class=ab>It asks for: '+s.fields.map(f=>esc(f.prompt)).join('; ')+'.</p>':'');
  $('dsave').hidden=true}
 else{
  $('dfields').innerHTML=(tg!=S.node?`<p class=ab>This account is for <b>${SHORT[tg]}</b>, which runs ${esc(s.label)}. It goes to the Pi over the Pi's own secure connection to this site: the website keeps it in memory only until the Pi collects it (within about a minute), then forgets it. It is never saved here or synced.</p>`:'')+
   s.fields.map((f,i)=>{const set=fieldSet(s,tg,f);return `<label for=f${i}>${esc(f.prompt)}</label>`+
   `<input id=f${i} name="${esc(f.name)}" type="${f.secret?'password':'text'}" autocomplete="off" spellcheck=false `+
   `value="${f.secret||tg!=S.node?'':esc(f.value||'')}" placeholder="${set?'stored: leave blank to keep':'required'}">`}).join('')+
   (s.fields.some(f=>f.secret&&fieldSet(s,tg,f))?'<p class=ab>Changing a URL or account needs the secrets typed again.</p>':'');
  $('dsave').hidden=false}
 $('dlg').showModal()}
$('frm').addEventListener('submit',async e=>{
 if(e.submitter&&e.submitter.value!='save')return;
 e.preventDefault();const fields={};
 for(const i of $('dfields').querySelectorAll('input'))if(i.value.trim())fields[i.name]=i.value;
 $('dsave').disabled=true;$('dmsg').className='';$('dmsg').textContent='Saving and testing…';
 try{const j=await postJSON('/api/source-credentials',{source:cur.source,fields,node:cur.tgt});
  for(const i of $('dfields').querySelectorAll('input[type=password]'))i.value='';
  if(j.relayed){$('dmsg').className='good';$('dmsg').textContent='Sent. The Pi collects it within about a minute and tries it; this card says when it has, and Status shows whether it works.';await load();return}
  const ok=j.state!='failing';$('dmsg').className=ok?'good':'bad';
  $('dmsg').textContent='Saved '+j.saved.join(', ')+'. '+(j.state?(ok?'It works.':'But it fails: '+(j.message||'no reason given')):'');
  await load()}
 catch(err){$('dmsg').className='bad';$('dmsg').textContent=err.message}
 finally{$('dsave').disabled=false}});
document.addEventListener('click',e=>{const b=e.target.closest('button[data-act]');if(b){act(b.dataset.src,b.dataset.act);return}
 const g=e.target.closest('[data-show]');if(g){show=g.dataset.show;
  for(const x of document.querySelectorAll('[data-show]'))x.classList.toggle('on',x==g);render()}});
document.addEventListener('change',e=>{const s=e.target.closest('select[data-act]');if(s)act(s.dataset.src,s.dataset.act=='pause'?'pause':'runs',s.value)});
$('q').addEventListener('input',render);
const load=live(async last=>{const got=await getJSON('api/sources');if(last()){S=got;if(!$('dlg').open)render()}});
load();poll(load,30000)</script>"""


# Help: the repo's own docs, rendered in the page as DOM nodes (never as an
# HTML string, so a doc can't inject markup); links only to http(s), in-page
# anchors and the other help pages.
_HELP_PAGE = r"""<!doctype html><meta charset=utf-8><title>netinventory help</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box}
.docs{display:flex;gap:6px;flex-wrap:wrap;margin:0 0 12px}
.docs a{border:1px solid var(--line);border-radius:6px;padding:4px 10px;text-decoration:none;color:var(--muted);font-size:13px}
.docs a.on{color:var(--accent);border-color:var(--accent)}
#doc{max-width:56rem;line-height:1.55;font-size:14px}
#doc h1{font-size:1.4rem}#doc h2{font-size:1.15rem;margin-top:1.6em;border-bottom:1px solid var(--line);padding-bottom:4px}
#doc h3{font-size:1rem;margin-top:1.3em}#doc h4{font-size:.95rem}
#doc code{font-size:12.5px;background:var(--surface-2);border-radius:4px;padding:0 4px}
#doc pre{background:var(--surface-2);border:1px solid var(--line);border-radius:8px;padding:10px 12px;overflow-x:auto}
#doc pre code{background:none;padding:0}
#doc table{border-collapse:collapse;display:block;overflow-x:auto;font-size:13px}
#doc th,#doc td{border:1px solid var(--line);padding:4px 8px;text-align:left;vertical-align:top}
#doc blockquote{border-left:3px solid var(--line);margin:0;padding:2px 12px;color:var(--muted)}
#doc a{color:var(--accent)}
.mut{color:var(--muted)}
__THEME__</style>
<h1>Help</h1>
<div class=docs id=docs></div>
<div id=doc class=mut>loading…</div>
<script>
const $=id=>document.getElementById(id);
function h(tag,attrs,...kids){const e=document.createElement(tag);
 for(const [k,v] of Object.entries(attrs||{}))if(v!=null)e.setAttribute(k,v);
 for(const k of kids.flat())e.append(k instanceof Node?k:String(k));return e}
const slug=s=>s.toLowerCase().replace(/[^a-z0-9 -]/g,'').trim().replace(/ +/g,'-');
// links between the docs, as their file names appear in them
const DOC_LINKS={'README.md':'readme','../README.md':'readme','engine/README.md':'engine',
 'app/README.md':'app','../app/README.md':'app'};
function safeHref(href){
 href=href.trim();
 if(/^https?:\/\//i.test(href))return {href,external:true};
 if(href.startsWith('#'))return {href};
 const [file,anchor]=href.replace(/^(\.\/)+/,'').split('#');
 const doc=DOC_LINKS[file];
 if(doc)return {href:'?doc='+doc+(anchor?'#'+anchor:'')};
 return null}
function inline(text){
 const out=[],re=/(`[^`]+`)|(\*\*[^*]+\*\*)|(\[[^\]]+\]\([^)\s]+\))|(\*[^*\s][^*]*\*|_[^_\s][^_]*_)/g;
 let last=0,m;
 while((m=re.exec(text))){
  if(m.index>last)out.push(text.slice(last,m.index));
  const t=m[0];
  if(m[1])out.push(h('code',{},t.slice(1,-1)));
  else if(m[2])out.push(h('strong',{},inline(t.slice(2,-2))));
  else if(m[3]){const [,label,href]=t.match(/^\[([^\]]+)\]\(([^)\s]+)\)$/),s=safeHref(href);
   out.push(s?h('a',{href:s.href,target:s.external?'_blank':null,rel:s.external?'noopener noreferrer':null},inline(label)):inline(label))}
  else if(m[4])out.push(h('em',{},inline(t.slice(1,-1))));
  last=m.index+t.length}
 if(last<text.length)out.push(text.slice(last));
 return out}
const cells=row=>row.trim().replace(/^\||\|$/g,'').split('|').map(c=>c.trim());
function render(md){
 const frag=document.createDocumentFragment(),lines=md.replace(/\r/g,'').split('\n'),para=[];
 const flush=()=>{if(para.length)frag.append(h('p',{},inline(para.join(' '))));para.length=0};
 let i=0;
 while(i<lines.length){
  const line=lines[i];
  if(/^```/.test(line)){flush();const code=[];i++;
   while(i<lines.length&&!/^```/.test(lines[i])){code.push(lines[i]);i++}
   frag.append(h('pre',{},h('code',{},code.join('\n'))));i++;continue}
  const hm=line.match(/^(#{1,4})\s+(.*)$/);
  if(hm){flush();frag.append(h('h'+hm[1].length,{id:slug(hm[2].replace(/`/g,''))},inline(hm[2])));i++;continue}
  if(/^\s*\|/.test(line)&&i+1<lines.length&&/^\s*\|?\s*:?-{3,}/.test(lines[i+1])){flush();
   const head=cells(line);i+=2;const rows=[];
   while(i<lines.length&&/^\s*\|/.test(lines[i])){rows.push(cells(lines[i]));i++}
   frag.append(h('table',{},h('thead',{},h('tr',{},head.map(c=>h('th',{},inline(c))))),
    h('tbody',{},rows.map(r=>h('tr',{},r.map(c=>h('td',{},inline(c))))))));continue}
  const lm=line.match(/^(\s*)([-*]|\d+\.)\s+(.*)$/);
  if(lm){flush();const list=h(/\d/.test(lm[2])?'ol':'ul');
   while(i<lines.length){const m2=lines[i].match(/^(\s*)([-*]|\d+\.)\s+(.*)$/);
    if(m2){list.append(h('li',{},inline(m2[3])));i++}
    else if(/^\s{2,}\S/.test(lines[i])&&list.lastChild){list.lastChild.append(' ',...inline(lines[i].trim()));i++}
    else break}
   frag.append(list);continue}
  if(/^>\s?/.test(line)){flush();const q=[];
   while(i<lines.length&&/^>\s?/.test(lines[i])){q.push(lines[i].replace(/^>\s?/,''));i++}
   frag.append(h('blockquote',{},h('p',{},inline(q.join(' ')))));continue}
  if(/^<\/?[a-z][^>]*>\s*$/i.test(line.trim())){flush();i++;continue}   // raw HTML: skipped
  if(!line.trim()){flush();i++;continue}
  para.push(line.trim());i++}
 flush();return frag}
async function load(){
 let idx=[];
 try{idx=await getJSON('api/help')}catch(e){}
 if(!idx.length){$('doc').textContent='No help pages on this copy.';return}
 const want=new URLSearchParams(location.search).get('doc');
 const cur=idx.find(d=>d.id==want)||idx[0];
 $('docs').replaceChildren(...idx.map(d=>h('a',{href:'?doc='+d.id,class:d.id==cur.id?'on':null},d.title)));
 try{const d=await getJSON('api/help/'+encodeURIComponent(cur.id));
  $('doc').className='';$('doc').replaceChildren(render(d.markdown||''));
  if(location.hash){const el=document.getElementById(decodeURIComponent(location.hash.slice(1)));if(el)el.scrollIntoView()}}
 catch(e){$('doc').textContent='This help page could not be loaded.'}}
load()</script>"""

# Sync to apps: preview, then apply, a push of names and rooms to an app.
_SYNC_PAGE = r"""<!doctype html><meta charset=utf-8><title>netinventory sync to apps</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box}
.card{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:10px 14px;margin:0 0 12px}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin:6px 0}
.row label{font-size:13px;color:var(--muted)}
select,input{padding:5px 8px;font:13px system-ui;border-radius:6px}
.btn{border:1px solid var(--line);border-radius:6px;padding:4px 12px;cursor:pointer;font:13px system-ui}
.btn.pri{font-weight:600}.btn[disabled]{opacity:.5;cursor:default}
.mut{color:var(--muted);font-size:12.5px}.bad{color:var(--weak)}.okc{color:var(--good)}
.res{border-top:1px solid var(--line);padding:8px 0}
.res h3{font-size:13.5px;margin:0 0 4px;display:flex;gap:8px;flex-wrap:wrap;align-items:baseline}
pre{background:var(--surface-2);border:1px solid var(--line);border-radius:8px;padding:8px 10px;max-height:22rem;overflow:auto;font-size:12px;margin:4px 0 0;white-space:pre-wrap}
__THEME__</style>
<h1>Sync to apps</h1>
<p class=mut>Push netinventory's names and rooms (Rooms page) to the apps that control your devices. It runs on the
copy that holds each app's account. <b>Preview</b> first: it lists every change and makes none. <b>Apply</b> makes them.</p>
<div class=card id=form></div>
<div class=card><b>Latest</b><div id=list class=mut>loading…</div></div>
<script>
const WRITABLE=__WRITABLE__;
const $=id=>document.getElementById(id);
let S=null,busy=false;
function form(){
 const a=S.apps.find(x=>x.app==$('app')?.value)||S.apps[0];
 const keep={app:a.app,mode:$('mode')?.value,device:$('dev')?.value||'',ca:$('ca')?.checked};
 const modes=a.modes.map(m=>`<option value="${m.mode}"${m.mode==keep.mode?' selected':''}>${esc(m.label)}</option>`).join('');
 const note=a.state!='on'?`<span class=bad>${esc(a.label)} is ${esc(a.state)} on the Sources page.</span>`
  :!a.ready?`<span class=bad>${esc(a.label)}'s account isn't set up on ${esc(a.runs_on_label)}.</span>`
  :`<span class=mut>Runs on ${esc(a.runs_on_label)}.</span>`;
 $('form').innerHTML=`<div class=row><label for=app>App</label><select id=app>${S.apps.map(x=>`<option value="${x.app}"${x.app==a.app?' selected':''}>${esc(x.label)}</option>`).join('')}</select>
  <label for=mode>Push</label><select id=mode>${modes}</select></div>
  <div class=row><label for=dev>Only one device (optional)</label><input id=dev maxlength=80 value="${esc(keep.device)}" placeholder="its name, old or new">
  ${a.app=='ha'?`<label><input type=checkbox id=ca${keep.ca?' checked':''}> create missing areas</label>`:''}</div>
  <div class=row>${WRITABLE?`<button class="btn pri" id=pv>Preview</button><button class=btn id=ap>Apply…</button>`:'<span class=mut>View only.</span>'} ${note}</div>`;
 $('app').onchange=form}
function list(){
 const P=S.pending.map(p=>`<div class=res><h3>${p.Apply?'Apply':'Preview'}: ${esc(p.App)} ${esc(p.Mode)}${p.Device?' · '+esc(p.Device):''}
  <span class=mut>waiting for ${esc((S.apps.find(a=>a.app==p.App)||{}).runs_on_label||'its copy')} · asked ${esc(seenAt(p.Requested))}</span></h3></div>`).join('');
 const R=S.results.map(r=>`<div class=res><h3>${r.apply?'Applied':'Preview'}: ${esc(r.app)} ${esc(r.mode)}${r.device?' · '+esc(r.device):''}
  <span class="${r.ok?'okc':'bad'}">${r.ok?'done':'failed'}</span><span class=mut>${esc(seenAt(r.at))}${r.by?' · '+esc(r.by):''}</span></h3>
  ${r.lines?`<pre>${esc(r.lines.join('\n'))}</pre>`:''}</div>`).join('');
 $('list').innerHTML=P+R||'Nothing yet.'}
async function ask(apply){
 if(busy)return;
 const app=$('app').value,mode=$('mode').value,a=S.apps.find(x=>x.app==app);
 if(apply&&!confirm(`Apply to ${a.label} now? This changes the app: ${$('mode').selectedOptions[0].text.toLowerCase()}. Preview first if you haven't.`))return;
 busy=true;
 await attempt('Not asked','/api/push',{app,mode,apply,device:$('dev').value,create_areas:!!$('ca')?.checked});
 busy=false;load()}
document.addEventListener('click',e=>{if(e.target.id=='pv')ask(false);if(e.target.id=='ap')ask(true)});
const load=live(async last=>{const got=await getJSON('api/push');if(last()){S=got;if(!$('app'))form();list()}});
load();poll(load,10000)</script>"""

# Room board: drag a device onto a room (or right-click > Move to) to set its
# Room in home.csv. Same look as _DASHBOARD; writes need --allow-write.
_ROOMS_PAGE = """<!doctype html><meta charset=utf-8><title>netinventory rooms</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
:root{--head:var(--surface-2)}
*{box-sizing:border-box}
body{font:13px system-ui;margin:1rem;color:var(--text);background:var(--surface)}
h1{font-size:1.2rem;margin:.2rem 0}
#sum{color:var(--muted);margin:.2rem 0 .6rem}
.bar{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:.7rem}
.bar input{padding:5px 8px;font:13px system-ui;border:1px solid var(--line);border-radius:6px}
#q{width:18rem;flex:0 1 18rem}
.spacer{flex:1}
.btn{border:1px solid var(--line);border-radius:6px;padding:4px 9px;background:var(--surface);cursor:pointer;
 font:13px system-ui;color:inherit;text-decoration:none}
.ro{background:var(--warn-bg);border:1px solid var(--warn-line);border-radius:6px;padding:6px 10px;margin-bottom:.7rem}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:10px;align-items:start}
.room{border:1px solid var(--line);border-radius:8px;background:var(--surface);min-height:90px}
.room h2{font-size:13px;margin:0;padding:6px 10px;background:var(--head);color:var(--text);
 border-radius:7px 7px 0 0;display:flex;justify-content:space-between}
.room h2 .n{font-weight:400;opacity:.8}
.room.unassigned h2{background:var(--fair)}
.room.over{outline:2px dashed var(--head);outline-offset:-2px;background:var(--hover)}
.list{padding:6px;display:flex;flex-direction:column;gap:4px}
.dev{background:var(--surface);border:1px solid var(--line);border-radius:6px;padding:4px 8px;cursor:grab;
 display:flex;align-items:center;gap:6px;user-select:none}
.dev:hover{border-color:var(--accent)}
.dev.saving{opacity:.5}
.dev .nm{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.dev .ren{width:100%;font:13px system-ui;padding:2px 4px;border:1px solid var(--accent);border-radius:4px}
.dev .sub{display:block;font-size:11px;color:var(--muted);overflow:hidden;text-overflow:ellipsis}
.dev .app{display:block;font-size:11px;color:var(--fair);white-space:normal}
.dev.unnamed{border-style:dashed;background:var(--surface)}
.dev.unnamed .nm{font-style:italic;color:var(--muted)}
.dev .net{display:block;font:10.5px ui-monospace,Menlo,monospace;color:var(--muted);
 white-space:normal}
.dev .ty{font-size:11px;color:var(--muted);background:var(--surface-2);border-radius:8px;padding:0 6px;
 align-self:flex-start;white-space:nowrap}
.dev .ty.todo{color:var(--fair);background:var(--warn-bg);border:1px dashed var(--warn-line)}
.dev .ty[title]{cursor:pointer}.dev .ty[title]:hover{outline:1px solid var(--accent)}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;flex:none}
.empty{color:var(--faint);padding:4px 4px 8px}
#menu{position:fixed;display:none;background:var(--surface);border:1px solid var(--line);border-radius:6px;
 box-shadow:0 4px 14px #0002;padding:4px 0;z-index:10;max-height:70vh;overflow:auto;min-width:170px}
#menu div{padding:4px 12px;cursor:pointer;white-space:nowrap}
#menu div:hover{background:var(--hover)}
#menu .hd{color:var(--muted);cursor:default;font-size:11px}#menu .hd:hover{background:none}
#menu .cur{font-weight:600}
#menu .del{color:var(--weak)}
.seg{display:inline-flex}.seg .btn{border-radius:0}.seg .btn:first-child{border-radius:6px 0 0 6px}
.seg .btn:last-child{border-radius:0 6px 6px 0}.seg .btn+.btn{border-left:none}.seg .btn.on{background:var(--head);color:var(--text)}
.bar select{padding:4px 6px;font:13px system-ui;border:1px solid var(--line);border-radius:6px;background:var(--surface);max-width:12rem}
.bar select.on{border-color:var(--head);background:var(--hover)}
.room h2 .portal{color:var(--text);text-decoration:none;margin-left:6px;opacity:.85}
.room h2 .portal:hover{opacity:1;text-decoration:underline}
.dev .guess{font-size:10.5px;color:var(--muted);font-style:italic}
.dev .open{font-size:11px;text-decoration:none;color:var(--muted);align-self:flex-start}
.room h2 .hed{cursor:pointer;opacity:.7;margin-left:6px;font-weight:400}.room h2 .hed:hover{opacity:1}
#ed{position:fixed;inset:0;background:#0004;display:none;align-items:flex-start;justify-content:center;
 padding-top:12vh;z-index:20}
#ed form{background:var(--surface);border-radius:8px;box-shadow:0 8px 30px #0003;padding:14px 16px;width:min(26rem,calc(100vw - 32px))}
#ed h3{margin:0 0 10px;font-size:14px}
#ed label{display:block;margin:8px 0 2px;color:var(--muted);font-size:12px}
#ed input[type=text]{width:100%;padding:5px 8px;font:13px system-ui;border:1px solid var(--line);border-radius:6px}
#ed .chk{display:flex;gap:6px;align-items:center;color:var(--text);font-size:13px}
#ed .hint{font-size:11px;color:var(--muted);margin-top:2px}
#ed .err{color:var(--weak);font-size:12px;min-height:1em;margin-top:8px}
#ed .row{display:flex;justify-content:flex-end;gap:6px;margin-top:10px}
#ed .pri{background:var(--head);color:var(--text);border-color:var(--head)}
__HISTCSS__
.dev{cursor:pointer}
__THEME__</style>
<h1 id=ttl>Rooms</h1><div id=sum>loading…</div>
<div id=ro class=ro style=display:none>Read-only: start with
 <code>netinv serve --allow-write</code> to move devices.</div>
<div class=bar>
 <input id=q type=search placeholder="Search devices…" aria-label="Search devices">
 <span class=seg><a class=btn id=byroom href="#room">By room</a><a class=btn id=bytype href="#type">By type</a><a class=btn id=byapp href="#app">By app</a></span>
 <select id=froom title="filter by room"></select><select id=ftype title="filter by type"></select><select id=fapp title="filter by app"></select>
 <button class=btn id=fclear type=button style=display:none>Clear filters</button>
 <span class=spacer></span>
 <a class=btn href="sync" title="push these names and rooms to Tuya, Kasa, Home Assistant or SmartThings">Sync to apps…</a>
 <form id=addf style="display:flex;gap:6px;margin:0">
  <input id=newroom placeholder="new room name" maxlength=40>
  <button class="btn pri" id=add type=submit>+ Room</button>
 </form>
</div>
<div class=grid id=g></div>
<div id=menu></div>
<dialog id=hv><div id=hvb></div></dialog>
<div id=ed><form id=edf autocomplete=off><h3 id=edt></h3><div id=edb></div><div class=err id=ede></div>
 <div class=row><button class=btn type=button id=edc>Cancel</button><button class="btn pri" type=submit>Save</button></div>
</form></div>
<script>
const WRITABLE=__WRITABLE__;
let B={rooms:[],types:[],apps:[],devices:[]},Q='';
// Three views of the same board: by room, by type (TODO first), and by app.
// A device's app is the one set in home.csv (Native), else the vendor cloud
// that reports it, else a guess from its name and vendor. Apps that also
// list it (Home Assistant, SmartThings) show it too, so one device can sit
// in several app columns. Dragging to an app column sets its app.
const mode=()=>({'#type':'type','#app':'app'})[location.hash]||'room';
const tyLabel=t=>t=='TODO'?'No type':t.replace('_',' ');
const appOf=k=>B.apps.find(a=>a.key==k);
const appLabel=k=>k?(appOf(k)||{label:k}).label:'No app';
const colsOf=d=>mode()=='room'?[B.rooms.includes(d.room)?d.room:'']
 :mode()=='type'?[B.types.includes(d.type)?d.type:'TODO']
 :(d.in_apps.length?d.in_apps:['']);
const cols=()=>mode()=='room'?['',...B.rooms]:mode()=='type'?['TODO',...B.types]:['',...B.apps.map(a=>a.key)];
const colName=c=>mode()=='room'?(c||'Unassigned'):mode()=='type'?tyLabel(c):appLabel(c);
const canDrag=()=>WRITABLE;
// Sub-filters, the same on every tab. '*' is "all"; '' is Unassigned / No app.
// Kept per browser so a filter survives a reload; storage may be blocked.
const F={room:'*',type:'*',app:'*'};
try{Object.assign(F,JSON.parse(localStorage.getItem('netinv.board.filters')||'{}'))}catch(e){}
// A link can carry filters too (/rooms?type=camera#room), so a view can be bookmarked.
new URLSearchParams(location.search).forEach((v,k)=>{if(k in F)F[k]=v});
const saveF=()=>{try{localStorage.setItem('netinv.board.filters',JSON.stringify(F))}catch(e){}};
const filtering=()=>Q||F.room!='*'||F.type!='*'||F.app!='*';
const passF=d=>(F.room=='*'||(F.room?d.room==F.room:!B.rooms.includes(d.room)))
 &&(F.type=='*'||(F.type=='TODO'?!B.types.includes(d.type):d.type==F.type))
 &&(F.app=='*'||(F.app?d.in_apps.includes(F.app):!d.in_apps.length));
const IP4=/^\\d{1,3}(\\.\\d{1,3}){3}$/;
// A device managed on its own web page (portal "local") links to its IP.
const localUrl=d=>{const a=appOf(d.app);return a&&a.portal=='local'&&IP4.test(d.ip||'')?'http://'+d.ip:''};
function pick(sel,key,opts){F[key]=fillSelect(sel,opts,F[key]);sel.classList.toggle('on',F[key]!='*')}
function syncFilters(){
 pick(froom,'room',[['*','All rooms'],['','Unassigned'],...B.rooms.map(r=>[r,r])]);
 pick(ftype,'type',[['*','All types'],['TODO','No type'],...B.types.map(t=>[t,tyLabel(t)])]);
 pick(fapp,'app',[['*','All apps'],['','No app'],...B.apps.map(a=>[a.key,a.label])]);
 fclear.style.display=filtering()?'':'none'}
const label=d=>d.name||d.device||d.seen_as||d.vendor||'Unknown device';
const prLabel=k=>((B.protocols||[]).find(p=>p.key==k)||{}).label||k;
function card(d,col){
 const todo=!d.type||d.type=='TODO';
 // The type badge is the type picker: click it to set the type.
 const ty=`<span class="ty${todo?' todo':''}"${WRITABLE?' title="set type"':''}>${todo?'set type':esc(d.type.replace('_',' '))}</span>`;
 const ls=d.status!='online'&&d.last_seen_at?'last seen '+seenAt(d.last_seen_at):'';
 const tip=[d.unnamed?'unnamed: right-click to name':'',d.name&&d.device&&d.name!=d.device?d.device:'',
  d.seen_as,d.vendor,d.ip,...d.macs,ls].filter(Boolean).join(' · ');
 const sub=d.seen_as&&d.seen_as.toLowerCase()!=label(d).toLowerCase()?`<span class=sub>${esc(d.seen_as)}</span>`:'';
 // A linked device names its hub and protocol; one with no MAC has no IP of
 // its own to show. A hub says how many connect through it.
 const via=d.via?'via '+d.via+(d.protocol?' ('+prLabel(d.protocol)+')':''):'';
 const nl=(d.linked||[]).length,hubN=nl?'⇄ '+nl+' connected':'';
 const nw=d.via&&!d.device?[via,hubN].filter(Boolean)
  :[via,d.ip,...d.macs,hubN].filter(Boolean);
 if(ls)nw.unshift(ls);
 if(mode()!='room')nw.unshift(d.room?'⌂ '+d.room:'⌂ no room');
 if(mode()!='app')nw.push(appLabel(d.app));
 const net=nw.length?`<span class=net>${nw.map(esc).join(' · ')}</span>`:'';
 // In its own app's column, say when that app is only a guess (drag to confirm).
 const guess=mode()=='app'&&col&&col==d.app&&!d.app_set?' <span class=guess>guessed</span>':'';
 const lu=localUrl(d);
 const open=lu?`<a class=open href="${esc(lu)}" target=_blank rel=noopener title="open ${esc(lu)}">↗</a>`:'';
 // What each app calls it, only where that differs from the name shown here.
 const an=Object.entries(d.apps||{}).filter(([p,n])=>n.toLowerCase()!=label(d).toLowerCase());
 const app=an.length?`<span class=app>${an.map(([p,n])=>`${esc(p)}: ${esc(n)}`).join(' · ')}</span>`:'';
 return `<div class="dev${d.unnamed?' unnamed':''}" draggable=${canDrag()} data-id="${esc(d.id)}" title="${esc(tip)}">`+
  `${statusDot(d.status)}`+
  `<span class=nm>${esc(label(d))}${guess}${sub}${app}${net}</span>${open}${ty}</div>`}
// An app column's header links to the app's management portal.
function portalLink(c){const a=mode()=='app'&&appOf(c);if(!a||!a.portal)return '';
 if(a.portal=='local')return ' <span class=portal title="managed on each device\\'s own page: use the ↗ on its card">(local)</span>';
 return ` <a class=portal href="${esc(a.portal)}" target=_blank rel=noopener title="open the ${esc(a.label)} portal">↗</a>`}
function render(){
 syncFilters();
 const shown=B.devices.filter(d=>passF(d)&&(!Q||[label(d),d.device,d.type,d.seen_as,d.vendor,d.via,d.ip,...d.macs,
  d.protocol&&prLabel(d.protocol),...Object.values(d.apps||{}),appLabel(d.app)].join(' ').toLowerCase().includes(Q)));
 const all=cols(),by={};all.forEach(c=>by[c]=[]);
 shown.forEach(d=>colsOf(d).forEach(c=>(by[c]||by[all[0]]).push(d)));
 Object.values(by).forEach(l=>l.sort((a,b)=>label(a).localeCompare(label(b))));
 const first=all[0];
 // While filtering, only the columns with a match are worth the space.
 const cs=filtering()?all.filter(c=>by[c].length):all;
 g.innerHTML=cs.map(c=>`<div class="room${c==first?' unassigned':''}" data-col="${esc(c)}">`+
  `<h2><span>${esc(colName(c))}${portalLink(c)}${editable(c)?'<span class=hed title="edit">✎</span>':''}</span>`+
  `<span class=n>${by[c].length}</span></h2>`+
  `<div class=list>${by[c].map(d=>card(d,c)).join('')||'<div class=empty>drop devices here</div>'}</div></div>`).join('')
  ||'<div class=empty>no devices match the filters</div>';
 const un=B.devices.filter(d=>!d.room).length,nn=B.devices.filter(d=>d.unnamed).length,
  nt=B.devices.filter(d=>!B.types.includes(d.type)).length,na=B.devices.filter(d=>!d.app).length,
  ng=B.devices.filter(d=>d.app&&!d.app_set).length;
 sum.textContent=`${B.devices.length} devices · ${B.rooms.length} rooms · ${un} unassigned · ${nt} no type · `+
  `${na} no app · ${ng} app guessed · ${nn} unnamed`+(filtering()?` · showing ${shown.length}`:'');
 ttl.textContent={room:'Rooms',type:'Types',app:'Apps'}[mode()];
 document.title='netinventory '+ttl.textContent.toLowerCase();
 byroom.classList.toggle('on',mode()=='room');bytype.classList.toggle('on',mode()=='type');
 byapp.classList.toggle('on',mode()=='app');
 addf.style.display=WRITABLE?'flex':'none';
 newroom.placeholder='new '+mode()+' name';add.textContent='+ '+{room:'Room',type:'Type',app:'App'}[mode()]}
__HISTJS__
async function move(id,room){
 const d=B.devices.find(x=>x.id==id);if(!d||d.room==room)return;
 if(d.unnamed){say('Name this device first; it moves to '+(room||'Unassigned')+' once named.');
  startRename(id,nid=>move(nid,room));return}
 const was=d.room;d.room=room;render();
 try{await postJSON('/api/room',{id,room})}
 catch(e){d.room=was;render();say('Move failed: '+e.message,true)}}
async function retype(id,type){
 const d=B.devices.find(x=>x.id==id);if(!d)return;
 const t=type=='TODO'?'':type;if((d.type||'TODO')==(t||'TODO'))return;
 if(d.unnamed){say('Name this device first; its type is set once named.');
  startRename(id,nid=>retype(nid,type));return}
 const was=d.type;d.type=t||'TODO';render();
 try{await postJSON('/api/type',{id,type:t})}
 catch(e){d.type=was;render();say('Type change failed: '+e.message,true)}}
// Set the app a device belongs to ('' = No app, kept as "none" so nothing is guessed).
async function reapp(id,app){
 const d=B.devices.find(x=>x.id==id);if(!d)return;if(d.app==app&&d.app_set)return;
 if(d.unnamed){say('Name this device first; its app is set once named.');
  startRename(id,nid=>reapp(nid,app));return}
 const was={app:d.app,app_set:d.app_set,in_apps:d.in_apps};
 // Columns from reporting apps stay; only its own app moves.
 const rep=d.in_apps.filter(k=>k!=d.app);
 Object.assign(d,{app,app_set:true,in_apps:[...new Set([app,...rep].filter(Boolean))]});render();
 try{await postJSON('/api/app',{id,app:app||'none'})}
 catch(e){Object.assign(d,was);render();say('App change failed: '+e.message,true)}}
async function remove(id){
 const d=B.devices.find(x=>x.id==id);if(!d)return;
 try{await postJSON('/api/delete',{id});B.devices=B.devices.filter(x=>x!==d);render();
  say(`Deleted '${label(d)}'.`)}
 catch(e){say('Delete failed: '+e.message,true)}}
let dragId=null;
g.addEventListener('dragstart',e=>{const el=e.target.closest('.dev');if(!el)return;
 dragId=el.dataset.id;e.dataTransfer.setData('text/plain',dragId);e.dataTransfer.effectAllowed='move'});
// The device id travels in dataTransfer, so the drop works even when the
// browser fires dragend first (dragId is only a "drag in progress" flag).
const isDev=e=>[...e.dataTransfer.types].includes('text/plain');
const dropOn=(e,rm)=>{e.preventDefault();e.dataTransfer.dropEffect='move';
 g.querySelectorAll('.over').forEach(x=>x!=rm&&x.classList.remove('over'));rm.classList.add('over')};
g.addEventListener('dragenter',e=>{const rm=e.target.closest('.room');if(rm&&isDev(e))dropOn(e,rm)});
g.addEventListener('dragover',e=>{const rm=e.target.closest('.room');if(rm&&isDev(e))dropOn(e,rm)});
g.addEventListener('dragleave',e=>{const rm=e.target.closest('.room');
 if(rm&&!rm.contains(e.relatedTarget))rm.classList.remove('over')});
g.addEventListener('drop',e=>{const rm=e.target.closest('.room');if(!rm)return;
 e.preventDefault();rm.classList.remove('over');const id=e.dataTransfer.getData('text/plain')||dragId;
 dragId=null;if(id&&canDrag())({room:move,type:retype,app:reapp})[mode()](id,rm.dataset.col)});
g.addEventListener('dragend',()=>{dragId=null;g.querySelectorAll('.over').forEach(x=>x.classList.remove('over'))});
// ── Categories: each tab's columns (rooms, types, apps) can be added, edited
// and deleted. The first column (Unassigned / TODO / No app) is not one, nor
// is an app only a cloud report names (it is not in the list to edit).
const editable=c=>{const cs=cols();return WRITABLE&&!!c&&c!=cs[0]&&cs.includes(c)
 &&(mode()!='app'||!(appOf(c)||{}).extra)};
const owns=(k,c)=>d=>k=='room'?d.room==c:k=='type'?d.type==c:d.app==c;
const ownCount=(k,c)=>B.devices.filter(owns(k,c)).length;
const n_=(n,w)=>`${n} ${w}${n==1?'':'s'}`;
async function deleteCat(k,c,to){
 const name=k=='app'?appLabel(c):k=='type'?tyLabel(c):c;
 try{const j=k=='room'?await postJSON('/api/room-delete',{room:c,to})
   :k=='type'?await postJSON('/api/type-delete',{type:c,to}):await postJSON('/api/app-delete',{key:c});
  say(`Deleted ${k} '${name}'`+(!j.moved?'.':k=='app'?`; ${n_(j.moved,'device')} went back to a guess.`
   :`; ${n_(j.moved,'device')} moved to ${to?(k=='type'?tyLabel(to):to):(k=='type'?'TODO':'Unassigned')}.`));
  await load(true)}
 catch(e){say(`Delete ${k} failed: `+e.message,true)}}
// The edit form, for a new category (c '') or an existing one.
function field(id,lbl,val,hint,max){return `<label for=${id}>${lbl}</label><input type=text id=${id} `+
 `value="${esc(val||'')}" maxlength=${max||40}>`+(hint?`<div class=hint>${hint}</div>`:'')}
let edKind='',edCat='';
function openEditor(k,c,name){
 edKind=k;edCat=c;ede.textContent='';editing=true;menu.style.display='none';
 if(k=='room'){const r=B.room_info.find(x=>x.room==c)||{};
  edt.textContent=c?`Edit room '${c}'`:'New room';
  edb.innerHTML=field('e_name','Name',c||name)+
   field('e_floor','Floor',r.floor=='TODO'?'':r.floor,'Upstairs, Downstairs, Outside…',20)+
   field('e_alias','Aliases',r.aliases,'Other names for it, comma-separated (for voice apps)',120)+
   (c?'<div class=hint>A new name keeps the old one as an alias.</div>':'')}
 else if(k=='type'){
  edt.textContent=c?`Edit type '${tyLabel(c)}'`:'New type';
  edb.innerHTML=field('e_name','Name',c?c.replace(/_/g,' '):name,'Letters, digits and spaces; stored as lower_case')+
   `<label class=chk><input type=checkbox id=e_infra${B.infra.includes(c)?' checked':''}> `+
   `Infrastructure (a hub or network gear: never offered to voice apps)</label>`}
 else{const a=appOf(c)||{};
  edt.textContent=c?`Edit app '${a.label}'`:'New app';
  edb.innerHTML=field('e_name','Name',a.label||name)+
   field('e_portal','Management portal',a.portal,"https://… where you manage it, or <code>local</code> "+
    "for gear managed on its own web page (its cards link to the device's IP)",300)+
   field('e_match','Match',a.match,'Words in a device\\'s name, hostname or vendor that mean this app, '+
    'separated by | (plain text: letters, digits, spaces, . _ + & \\' -), e.g. <code>ring|doorbell</code>. Blank: never guessed.',200)+
   (c?`<div class=hint>Key <code>${esc(c)}</code> (what home.csv Native holds) stays the same.</div>`:'')}
 ed.style.display='flex';setTimeout(()=>{const i=edb.querySelector('input');i.focus();i.select()})}
function closeEditor(){ed.style.display='none';editing=false;render()}
edc.addEventListener('click',closeEditor);
ed.addEventListener('mousedown',e=>{if(e.target==ed)closeEditor()});
ed.addEventListener('keydown',e=>{if(e.key=='Escape')closeEditor()});
edf.addEventListener('submit',async e=>{e.preventDefault();
 const v=id=>{const x=document.getElementById(id);return x?x.value.trim():''};const k=edKind,c=edCat;
 const name=v('e_name');if(!name){ede.textContent='A name is required.';return}
 try{let msg;
  if(k=='room'){let room=c,aliases=v('e_alias');
   if(!c){room=(await postJSON('/api/room-add',{room:name})).room;msg=`Added room '${room}'.`}
   else if(name!=c){room=(await postJSON('/api/room-rename',{room:c,name})).room;
    // The rename keeps the old name as an alias; the form's list must too.
    if(room.toLowerCase()!=c.toLowerCase()&&!aliases.toLowerCase().split(',').map(x=>x.trim()).includes(c.toLowerCase()))
     aliases=aliases?aliases+', '+c:c;
    msg=`Renamed '${c}' to '${room}'; '${c}' is kept as an alias.`}
   await postJSON('/api/room-edit',{room,floor:v('e_floor'),aliases});msg=msg||`Saved room '${room}'.`}
  else if(k=='type'){const infra=document.getElementById('e_infra').checked;
   const j=c?await postJSON('/api/type-edit',{type:c,name,infra}):await postJSON('/api/type-add',{name,infra});
   msg=c?`Saved type '${tyLabel(j.type)}'`+(j.moved&&j.type!=c?`; ${n_(j.moved,'device')} follow it.`:'.')
    :`Added type '${tyLabel(j.type)}'.`}
  else{const body={label:name,portal:v('e_portal'),match:v('e_match')};
   const j=c?await postJSON('/api/app-edit',{key:c,...body}):await postJSON('/api/app-add',body);
   msg=c?`Saved app '${name}'.`:`Added app '${name}' (key ${j.key}).`}
  ed.style.display='none';editing=false;await load(true);say(msg)}
 catch(err){ede.textContent=err.message}});
function showMenu(id,html,x,y){menu.innerHTML=html;menu.dataset.id=id;menu.dataset.cat='';menu.style.display='block';
 const w=menu.offsetWidth,h=menu.offsetHeight;
 menu.style.left=Math.min(x,innerWidth-w-8)+'px';menu.style.top=Math.min(y,innerHeight-h-8)+'px'}
const typeList=d=>`<div class=hd>Type of ${esc(label(d))}</div>`+['TODO',...B.types].map(t=>
 `<div data-type="${esc(t)}" class="${t==(d.type||'TODO')?'cur':''}">${esc(tyLabel(t))}</div>`).join('');
const appList=d=>`<div class=hd>App of ${esc(label(d))}${d.app&&!d.app_set?' (guessed)':''}</div>`+
 ['',...B.apps.map(a=>a.key)].map(k=>
 `<div data-app="${esc(k)}" class="${k==d.app?'cur':''}">${esc(appLabel(k))}</div>`).join('');
// Click a type badge: pick the type right there.
// Click a card (not its type badge, ↗ link or rename box) for its details and history.
g.addEventListener('click',e=>{const el=e.target.closest('.dev');
 if(!el||e.target.closest('.ty,a,input')||getSelection().toString())return;
 const d=B.devices.find(x=>x.id==el.dataset.id);if(d)showCard(d)});
function showCard(d){const lu=localUrl(d);
 const an=Object.entries(d.apps||{}).map(([p,n])=>`${esc(p)}: ${esc(n)}`).join('<br>');
 showHistory({title:label(d),status:d.status,device:d.device||'',board:d.id,
  meta:[d.type&&d.type!='TODO'?d.type.replace('_',' '):'',d.room?'⌂ '+d.room:'no room',appLabel(d.app)],
  facts:[['Status',esc(d.status||'unknown')+(d.status!='online'&&d.last_seen_at?' · last seen '+esc(seenAt(d.last_seen_at)):'')],
   ['Device',d.device&&d.device!=label(d)?esc(d.device):''],['Seen on the network as',esc(d.seen_as||'')],
   ['Vendor',esc(d.vendor||'')],['IP',esc(d.ip||'')],
   ['In apps',an],['Its own page',lu?`<a href="${esc(lu)}" target=_blank rel=noopener>${esc(lu)}</a>`:'']],
  macs:d.macs||[],mac:d.last_mac,
  nomac:d.via&&!d.device?`It has no MAC or IP of its own; it reaches the network through ${d.via}`+
   (d.hub_ip?` (${d.hub_ip})`:'')+'.':''})}
g.addEventListener('click',e=>{const b=e.target.closest('.ty');if(!b||!WRITABLE)return;
 e.stopPropagation();const d=B.devices.find(x=>x.id==b.closest('.dev').dataset.id);if(!d)return;
 const r=b.getBoundingClientRect();showMenu(d.id,typeList(d),r.left,r.bottom+2)});
// A column header's ✎ edits it; right-click it to edit or delete.
g.addEventListener('click',e=>{const p=e.target.closest('.room h2 .hed');if(!p)return;
 const c=p.closest('.room').dataset.col;if(editable(c))openEditor(mode(),c)});
g.addEventListener('contextmenu',e=>{const h=e.target.closest('.room h2');if(!h)return;
 const c=h.closest('.room').dataset.col;if(!editable(c))return;
 e.preventDefault();e.stopImmediatePropagation();const k=mode();
 showMenu('',`<div class=hd>${esc(colName(c))} · ${n_(ownCount(k,c),'device')}</div>`+
  `<div data-act=cat-edit>Edit ${k}…</div><div data-act=cat-delete class=del>Delete ${k}…</div>`,
  e.clientX,e.clientY);menu.dataset.cat=c});
g.addEventListener('contextmenu',e=>{const el=e.target.closest('.dev');if(!el||!WRITABLE)return;
 e.preventDefault();const d=B.devices.find(x=>x.id==el.dataset.id);
 // Only devices with no MAC can go: a scanned one would come back next scan.
 const del=d.id.startsWith('name:')?'<div data-act=delete class=del>Delete…</div>':'';
 const rooms=`<div class=hd>Move ${esc(label(d))} to</div>`+['',...B.rooms].map(r=>
  `<div data-room="${esc(r)}" class="${r==d.room?'cur':''}">${r?esc(r):'Unassigned'}</div>`).join('');
 const types=typeList(d),apps=appList(d);
 // The current tab's list comes first.
 const lists={room:rooms+types+apps,type:types+rooms+apps,app:apps+rooms+types}[mode()];
 showMenu(d.id,`<div data-act=rename>Rename…</div>${del}`+lists,e.clientX,e.clientY)});
menu.addEventListener('click',e=>{
 const cat=menu.dataset.cat,k=mode();
 if(e.target.closest('[data-act=cat-edit]')){openEditor(k,cat);return}
 // Deleting: an empty one, or an app (its devices go back to a guess), takes
 // a second click; a room or type with devices asks where they go, and
 // picking the destination is the confirmation.
 const rd=e.target.closest('[data-act=cat-delete]');
 if(rd){const n=ownCount(k,cat);
  if(!n||k=='app'){if(!rd.dataset.armed){rd.dataset.armed=1;
    rd.textContent=n?`Click again: its ${n_(n,'device')} go back to a guess`:`Click again to delete '${colName(cat)}'`;return}
   menu.style.display='none';deleteCat(k,cat,'');return}
  // The clicked item is replaced, so keep this click from reaching the
  // document's "click outside closes the menu" handler.
  e.stopPropagation();
  const others=(k=='room'?B.rooms:B.types).filter(x=>x!=cat);
  menu.innerHTML=`<div class=hd>Delete '${esc(colName(cat))}' and move its ${n_(n,'device')} to</div>`+
   ['',...others].map(x=>`<div data-to="${esc(x)}">${esc(x?colName(x):(k=='room'?'Unassigned':'TODO'))}</div>`).join('');
  return}
 const to=e.target.closest('[data-to]');
 if(to){menu.style.display='none';deleteCat(k,cat,to.dataset.to);return}
 if(e.target.closest('[data-act=rename]')){menu.style.display='none';startRename(menu.dataset.id);return}
 // Delete takes a second click (no confirm(): embedded browsers block it).
 const dl=e.target.closest('[data-act=delete]');
 if(dl){if(!dl.dataset.armed){dl.dataset.armed=1;dl.textContent='Click again to delete';return}
  menu.style.display='none';remove(menu.dataset.id);return}
 const ty=e.target.closest('[data-type]');
 if(ty){menu.style.display='none';retype(menu.dataset.id,ty.dataset.type);return}
 const ap=e.target.closest('[data-app]');
 if(ap){menu.style.display='none';reapp(menu.dataset.id,ap.dataset.app);return}
 const it=e.target.closest('[data-room]');if(!it)return;
 menu.style.display='none';move(menu.dataset.id,it.dataset.room)});
// Rename in place on the card: Enter saves, Escape or leaving the field cancels.
let editing=false;
// An unnamed MAC becomes a device when named; then(newId) runs right after.
function startRename(id,then){const d=B.devices.find(x=>x.id==id);
 const el=[...g.querySelectorAll('.dev')].find(x=>x.dataset.id==id);if(!d||!el)return;
 editing=true;el.draggable=false;const nm=el.querySelector('.nm');
 nm.innerHTML=`<input class=ren value="${esc(label(d))}" maxlength=60>`;
 const inp=nm.querySelector('input');inp.focus();inp.select();let done=false;
 const finish=async save=>{if(done)return;done=true;const name=inp.value.trim();
  if(!save||!name||name==label(d)&&!d.unnamed){editing=false;render();return}
  let ok=false;
  try{const j=await postJSON('/api/rename',{id,name});
   Object.assign(d,{id:j.id,name:j.name,device:d.device||d.unnamed?j.name:d.device,unnamed:false});ok=true;
   if(j.warnings.length)say(`Renamed to '${j.name}'. Not to the naming standard yet: `+j.warnings.join('; '))}
  catch(e){say('Rename failed: '+e.message,true)}
  editing=false;render();if(ok&&then)then(d.id)};
 inp.addEventListener('keydown',e=>{if(e.key=='Enter')finish(true);if(e.key=='Escape')finish(false)});
 inp.addEventListener('blur',()=>finish(false))}
document.addEventListener('click',e=>{if(!menu.contains(e.target))menu.style.display='none'});
document.addEventListener('keydown',e=>{if(e.key=='Escape')menu.style.display='none'});
// The bar's add box adds to the current tab: a room or a type straight away,
// an app through the edit form (it wants a portal and a match too).
addf.addEventListener('submit',async e=>{e.preventDefault();const name=newroom.value.trim(),k=mode();
 if(!name){newroom.focus();return}
 if(k=='app'){newroom.value='';openEditor('app','',name);return}
 try{if(k=='room'){const j=await postJSON('/api/room-add',{room:name});
    say(B.rooms.includes(j.room)?`'${j.room}' already exists`:`Added room '${j.room}'.`)}
  else{const j=await postJSON('/api/type-add',{name});say(`Added type '${tyLabel(j.type)}'.`)}
  newroom.value='';await load(true)}
 catch(e){say(`Add ${k} failed: `+e.message,true)}});
q.addEventListener('input',()=>{Q=q.value.toLowerCase();render()});
[[froom,'room'],[ftype,'type'],[fapp,'app']].forEach(([s,k])=>s.addEventListener('change',()=>{
 F[k]=s.value;saveF();render()}));
fclear.addEventListener('click',()=>{F.room=F.type=F.app='*';saveF();Q='';q.value='';render()});
if(!WRITABLE){ro.style.display='block';addf.style.display='none'}
addEventListener('hashchange',render);
// The 15 s refresh waits while something is being dragged, edited or picked;
// load(true) is a save asking for the new state now. Asked again when the
// answer is in: a rename may have begun meanwhile, and drawing would end it.
const onDeviceChange=()=>load(true);
const inUse=()=>dragId!=null||editing||menu.style.display=='block';
const fetchBoard=live(async last=>{const got=await getJSON('api/board');if(last()&&!inUse()){B=got;render()}});
async function load(force){if(force||!inUse())await fetchBoard()}
load();poll(load,15000)</script>"""


class MissGuard:
    """Wrong-token limiter, per client address and shared by every request
    thread: MAX misses from one address within WINDOW seconds lock that
    address (only) out for WINDOW seconds, and each miss costs its sender a
    DELAY (outside the lock, so other clients aren't held up)."""
    MAX, WINDOW, DELAY = 10, 600, 1.0

    def __init__(self, what="agent tokens", locks="its agent sync"):
        import threading
        self.what, self.locks = what, locks       # for the log line
        self._lock = threading.Lock()
        self._fails = {}                 # address -> [miss times]
        self._until = {}                 # address -> locked until

    def locked(self, addr):
        with self._lock:
            return time.time() < self._until.get(addr, 0.0)

    def fail(self, addr):
        with self._lock:
            now = time.time()
            fails = [t for t in self._fails.get(addr, []) if now - t < self.WINDOW] + [now]
            if len(fails) >= self.MAX:
                self._until[addr], fails = now + self.WINDOW, []
                warn(f"{self.MAX} wrong {self.what} from {addr}: {self.locks} locked "
                     f"for {self.WINDOW // 60} minutes")
            self._fails[addr] = fails
        time.sleep(self.DELAY)


class HostCheck:
    """The Host header names that address this server: localhost names,
    this machine's names, its LAN address, and serve_hosts (any port).
    The LAN address is looked up again on a miss, in case DHCP moved it."""

    def __init__(self, bind):
        self.names = {"localhost", "127.0.0.1", "[::1]", bind.lower()}
        hn = socket.gethostname().lower()
        self.names |= {hn, hn.split(".")[0], hn.split(".")[0] + ".local"}
        # other names you reach it by (a router's 'mac-studio.lan'), comma-separated
        self.names |= {n.strip().lower() for n in SERVE_HOSTS.split(",") if n.strip()}
        self._add_lan()

    def _add_lan(self):
        ip = _lan_ip()
        if ip:
            self.names.add(ip)

    def ok(self, host):
        # Only the name matters: a rebinding page sends its own name whatever
        # the port, and a reverse proxy (Caddy on the Pi) forwards the port
        # the browser used, not ours.
        h = host.strip().lower()
        name, _, port = h.rpartition(":") if not h.endswith("]") else (h, "", "")
        if not name or not port.isdigit():
            name = h
        if name in self.names:
            return True
        self._add_lan()
        return name in self.names


def _client_key(addr, headers):
    """Who to count wrong tokens against (and log a refusal under). Behind a reverse proxy on this
    machine every request comes from loopback, so use the address the proxy
    reports (the last X-Forwarded-For entry, the one the proxy itself added).
    A direct client's own X-Forwarded-For is ignored: it could forge it.
    A proxy elsewhere (Caddy in another container) is trusted only when its
    address is in trusted_proxies; otherwise every client would share the
    proxy's address, and one stranger's misses would lock everyone out."""
    xff = headers.get("X-Forwarded-For", "") if _trusted_proxy(addr) else ""
    return xff.split(",")[-1].strip() or addr


def _trusted_proxy(addr):
    return addr in ("127.0.0.1", "::1") or _in_trusted(addr)


def _local_client(addr, headers=None):
    """True for a request from this machine itself, which may always edit.
    Not when a reverse proxy forwarded it (Caddy on the Pi always adds
    X-Forwarded-For): the proxy connects from loopback for every LAN
    client. A local caller adding the header only loses its exemption."""
    if headers is not None and (headers.get("X-Forwarded-For") or headers.get("Forwarded")
                                or headers.get("X-Real-IP")):
        return False
    return addr in ("127.0.0.1", "::1")


def _in_trusted(addr, single_hosts_only=False):
    import ipaddress
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    for n in TRUSTED_PROXIES.split(","):
        try:
            net = ipaddress.ip_network(n.strip(), strict=False) if n.strip() else None
        except ValueError:
            continue
        if net is None or (single_hosts_only and net.num_addresses != 1):
            continue
        if ip in net:
            return True
    return False


def _proxy_vouches(addr):
    """True when addr is a sign-in proxy: an entry in trusted_proxies that
    names one host (a range is fine for X-Forwarded-For, but an identity is
    believed only from the one proxy that sets it, not from every container
    on a network). Loopback doesn't count: the Pi's Caddy forwards LAN
    clients from loopback and passes their own headers through."""
    return _in_trusted(addr, single_hosts_only=True)


_IDENTITY_HEADERS = ("X-Auth-Request-Email", "X-Auth-Request-User", "X-Auth-Request-Groups")


def signed_in(addr, headers):
    """(email, groups) the sign-in proxy vouches for, or ('', set()). The
    proxy (Caddy on betty) strips these headers from what clients send and
    sets them from the Entra session, so they're believed only from it, and
    not at all when any of them comes twice (something added its own)."""
    if headers is None or not _proxy_vouches(addr):
        return "", set()
    get_all = getattr(headers, "get_all", None)
    if get_all and any(len(get_all(h) or []) > 1 for h in _IDENTITY_HEADERS):
        return "", set()
    email = (headers.get("X-Auth-Request-Email") or headers.get("X-Auth-Request-User")
             or "").strip()
    groups = {g.strip().lower() for g in (headers.get("X-Auth-Request-Groups") or "").split(",")
              if g.strip()}
    return email, groups


def editor_groups():
    return {g.strip().lower() for g in EDITOR_GROUPS.split(",") if g.strip()}


def can_edit(addr, headers):
    """(may this request edit, who it is). This machine always may; anyone
    else only when signed in through the proxy as a member of an
    editor_groups group. Everyone else can look but not change."""
    if _local_client(addr, headers):
        return True, "this machine"
    email, groups = signed_in(addr, headers)
    if email and groups & editor_groups():
        return True, email
    return False, email or _client_key(addr, headers or {})


# Sent with every response from serve. No CORS header (see _send). The pages
# keep their scripts inline, hence 'unsafe-inline'; everything else stays on
# this origin, and no other site may frame the pages (clickjacking an edit).
# Sent gzipped to a client that takes it: 7 times smaller for the inventory.
_PACKED = ("text/html", "application/json", "text/plain", "text/css")
_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'; object-src 'none'")


# Edits through serve, and refused attempts, one line each. It stays on this
# copy (sync never carries it, so the agent can't rewrite it) and is capped:
# past AUDIT_MAX bytes it moves to audit.csv.1 and a new one starts.
AUDIT_LOG = os.path.join(DATA_DIR, "audit.csv")
AUDIT_MAX = 1_000_000
AUDIT_KEYS = ("device", "mac", "id", "old", "room", "name", "type", "app", "key", "source")
# what the agent pushes from a scan, not anyone's edit
SCAN_FILES = {"devices.csv", "monitor_state.json", "events.csv", "app_rooms.csv",
              "battery_history.csv", "traffic.json", "source_health.json",
              "source_results.json", "nodes.json", "internet.json", "ha_presence.json",
              "signal_history.csv", "outbox.csv", "push_results.json"}
_audit_lock = threading.Lock()


def audit(who, action, target, status, detail=""):
    row = [now_stamp(), who, action, str(target)[:120], str(status), str(detail)[:300]]
    with _audit_lock:
        try:
            new = not os.path.exists(AUDIT_LOG)
            if not new and os.path.getsize(AUDIT_LOG) > AUDIT_MAX:
                os.replace(AUDIT_LOG, AUDIT_LOG + ".1")
                new = True
            with open(AUDIT_LOG, "a", newline="", encoding="utf-8") as f:
                w = csv.writer(f, delimiter=";")
                if new:
                    w.writerow(["Time", "Who", "Action", "Target", "Status", "Detail"])
                w.writerow(row)
        except OSError as e:
            warn(f"audit: couldn't write {AUDIT_LOG}: {e}")


def _security_headers(handler):
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Content-Security-Policy", _CSP)
    handler.send_header("X-Frame-Options", "DENY")
    handler.send_header("Referrer-Policy", "no-referrer")


def _lan_ip():
    """This machine's LAN address (no packet is sent: UDP connect only picks
    the route), or '' if there is none."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((SUBNET.split("/")[0], 9))
            return s.getsockname()[0]
    except OSError:
        return ""


# Shared by every page: send a write. Paths are made relative, so the pages
# also work under a reverse proxy's prefix (homehub serves them at /netinv/).
# Who may edit is the server's call (can_edit): a refusal comes back as a 403
# with its reason, which each page shows like any other error.
# Shared by the pages (_SHARED_JS): a last-seen timestamp
# ('YYYY-MM-DD' or 'YYYY-MM-DDTHH:MM:SS') as "today 10:12", "yesterday 23:15"
# or "Nov 27 23:15 (3d ago)".
# Tree: the board's devices as a tree, branching by room, app, type or hub.
# The model (what goes under what) is pure functions of the board, so
# tests/test_tree.py can run it in node without a browser.
_TREE_JS = r"""// ---- the tree's model: /api/board in, nodes out ----
const label=d=>d.name||d.device||d.seen_as||d.vendor||'Unknown device';
const nice=t=>(t||'').replace(/_/g,' ');
const byLabel=(a,b)=>!!a.unidentified-!!b.unidentified||label(a).localeCompare(label(b));
// The branches a device sits on, per dimension ('' = none). Several for apps:
// its own app, then every app that also reports it.
const DIMS={
 room:{one:'room',none:'Unassigned',of:(B,d)=>[B.rooms.includes(d.room)?d.room:''],
  order:B=>B.rooms,name:(B,k)=>k},
 app:{one:'app',none:'No app',of:(B,d)=>d.in_apps.length?d.in_apps:[''],
  order:B=>B.apps.slice().sort((a,b)=>a.label.localeCompare(b.label)).map(a=>a.key),
  name:(B,k)=>(B.apps.find(a=>a.key==k)||{label:k}).label},
 type:{one:'type',none:'No type',of:(B,d)=>[B.types.includes(d.type)?d.type:''],
  order:B=>B.types,name:(B,k)=>nice(k)}};
const dimName=(B,dim,k)=>k?DIMS[dim].name(B,k):DIMS[dim].none;
// The board with the appliances Sense detects (B.sense) as devices, connected
// through the Sense monitor. They exist only here, marked load.
function withSense(B){
 if(!(B.sense||[]).length)return B;
 const hub=id=>B.devices.find(d=>d.id==id);
 const loads=B.sense.map(s=>({id:s.id,name:s.name,device:'',room:s.room,type:'appliance',status:'',ip:'',macs:[],
  app:'sense',app_set:true,in_apps:['sense'],apps:{},via:hub(s.via_id)?label(hub(s.via_id)):'',via_id:s.via_id,
  protocol:'',linked:[],load:true,unidentified:s.unidentified}));
 return {...B,devices:[...B.devices.map(d=>{const l=loads.filter(x=>x.via_id==d.id);
  return l.length?{...d,linked:[...d.linked,...l.map(x=>({id:x.id,name:x.name}))]}:d}),...loads]}}
// F: {room, app, type, hub}, each '*' for all or '' for none; q: search text.
function matches(B,d,F,q){
 for(const k in DIMS)if(F[k]!='*'&&!DIMS[k].of(B,d).includes(F[k]))return false;
 if(F.hub!='*'&&!(F.hub?d.via_id==F.hub||d.id==F.hub:!d.via&&!d.linked.length))return false;
 if(!q)return true;
 const pr=(B.protocols||[]).find(p=>p.key==d.protocol);
 const hay=[label(d),d.device,d.room,nice(d.type),d.seen_as,d.vendor,d.via,label(B.devices.find(x=>x.id==d.via_id)||d),d.ip,...(d.macs||[]),pr&&pr.label,
  ...Object.values(d.apps||{}),...d.in_apps.map(k=>dimName(B,'app',k))].join(' ').toLowerCase();
 return q.toLowerCase().split(/\s+/).every(w=>hay.includes(w))}
// Device nodes for one branch. What connects through a hub goes under it; a
// linked device that isn't on this branch itself (a camera in another room)
// still shows under its hub, marked ctx and left out of the counts.
function nest(B,list,key){
 const here=new Set(list.map(d=>d.id)),placed=new Set();
 const mk=(d,k,trail,under)=>{placed.add(d.id);k+='/'+d.id;const t=new Set(trail).add(d.id);
  return {kind:'dev',key:k,d,ctx:!here.has(d.id),under,
   kids:B.devices.filter(x=>x.via_id==d.id&&!t.has(x.id)).sort(byLabel).map(x=>mk(x,k,t,true))}};
 const out=list.filter(d=>!here.has(d.via_id)).sort(byLabel).map(d=>mk(d,key,[],false));
 // two devices linked to each other have no top: start from either
 list.forEach(d=>{if(!placed.has(d.id))out.push(mk(d,key,[],false))});
 return out}
function branch(B,list,dim,sub,key,only){
 const by=new Map();
 list.forEach(d=>DIMS[dim].of(B,d).forEach(k=>{if(only!=null&&only!='*'&&k!=only)return;
  if(!by.has(k))by.set(k,[]);by.get(k).push(d)}));
 const known=DIMS[dim].order(B),keys=[...known.filter(k=>by.has(k)),
  ...[...by.keys()].filter(k=>k&&!known.includes(k)),...(by.has('')?['']:[])];
 return keys.map(k=>{const l=by.get(k),id=key+'/'+dim+':'+k;
  return {kind:'group',key:id,dim,val:k,name:dimName(B,dim,k),n:l.length,
   off:l.filter(d=>d.status=='offline').length,kids:sub&&sub!=dim?branch(B,l,sub,'',id,null):nest(B,l,id)}})}
// S: {by, then, F, q}
function buildTree(B,S){
 const list=B.devices.filter(d=>matches(B,d,S.F,S.q));let kids;
 if(S.by=='hub'){
  const on=d=>d.via_id||d.linked.length,linked=list.filter(on),rest=list.filter(d=>!on(d));
  // a linked device brings its hub along, so it is never shown without it
  const want=new Set(linked.map(d=>d.id)),hubs=B.devices.filter(d=>!want.has(d.id)
   &&linked.some(x=>x.via_id==d.id));
  const keep=new Set([...want,...hubs.map(d=>d.id)]);
  const mark=n=>{n.ctx=!want.has(n.d.id);n.kids.forEach(mark)};
  kids=nest(B,B.devices.filter(d=>keep.has(d.id)),'hub');kids.forEach(mark);
  // hubs that only tag along show what matched, not everything they carry
  const extra=new Set(hubs.map(d=>d.id));
  const prune=n=>{if(extra.has(n.d.id))n.kids=n.kids.filter(k=>!k.ctx||k.kids.length);n.kids.forEach(prune)};
  kids.forEach(prune);
  if(rest.length){const id='hub/none';kids.push({kind:'group',key:id,dim:'hub',val:'',name:'Not through a hub',
   n:rest.length,off:rest.filter(d=>d.status=='offline').length,
   kids:S.then?branch(B,rest,S.then,'',id,null):nest(B,rest,id)})}}
 else kids=branch(B,list,S.by,S.then,S.by,S.F[S.by]);
 return {kind:'root',key:'',n:list.length,kids}}
"""

_TREE_PAGE = r"""<!doctype html><meta charset=utf-8><title>netinventory tree</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box}
#sum{margin:.2rem 0 .6rem}
.bar{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:.6rem}
.btn{border:1px solid var(--line);border-radius:6px;padding:4px 9px;cursor:pointer;font:13px system-ui;text-decoration:none}
.bar input,.bar select{padding:5px 8px;font:13px system-ui;border-radius:6px;max-width:13rem}
.bar select.on{border-color:var(--accent);background:var(--hover)}
.bar label{color:var(--muted);display:flex;gap:5px;align-items:center}
#q{width:15rem;max-width:100%}
.spacer{flex:1}
.seg{display:inline-flex}.seg .btn{border-radius:0}.seg .btn:first-child{border-radius:6px 0 0 6px}
.seg .btn:last-child{border-radius:0 6px 6px 0}.seg .btn+.btn{border-left:none}
#t{position:relative;overflow-x:auto}
#t svg{position:absolute;left:0;top:0;pointer-events:none}
#t path{fill:none;stroke:var(--faint);stroke-width:1.5;opacity:.6}
#t path.link{stroke:var(--accent);opacity:.65}
#t path.hot{stroke:var(--accent);stroke-width:2.5;opacity:1}
.n{position:absolute;display:flex;align-items:center;gap:6px;white-space:nowrap}
.n button{font:inherit;color:inherit;background:none;border:0;padding:0;cursor:pointer;text-align:left}
.n button:focus-visible,.n a:focus-visible{outline:2px solid var(--accent);outline-offset:1px;border-radius:4px}
.n.root{font-weight:600;color:var(--accent)}
.n.group{border:1px solid var(--line);border-radius:7px;background:var(--surface-2);padding:0 8px}
.n.group:hover{border-color:var(--accent)}
.n.group .tg{flex:1;min-width:0;display:flex;align-items:center;gap:6px;align-self:stretch}
.n.group .nm{flex:1;font-weight:600}
.n .nm{overflow:hidden;text-overflow:ellipsis}
.n .ct{color:var(--muted);font-variant-numeric:tabular-nums}
.n .off{color:var(--fair);font-size:11px}
.n .car{width:16px;flex:none;color:var(--muted);text-align:center}
.n .portal{text-decoration:none}
#t .n.dev{padding:0 6px;border-radius:6px;background:none}
#t .n.dev:hover{background:var(--hover)}
.n.dev .dot{width:8px;height:8px;border-radius:50%;flex:none}
.n.dev .nm{min-width:5rem;flex:0 1 auto}
.n.dev .nm:hover{text-decoration:underline}
.n.dev.ctx .nm{color:var(--muted);font-style:italic}
#t .n.dev.hot{background:var(--hover);box-shadow:inset 0 0 0 1px var(--accent)}
.n .tags{display:flex;gap:4px;align-items:center;overflow:hidden;min-width:0;flex:0 100 auto}
.n .tag{flex:none;font-size:11px;line-height:17px;border:1px solid var(--line);border-radius:9px;padding:0 7px;color:var(--muted)}
.n button.tag{border:1px solid var(--line);padding:0 7px}
.n button.tag:hover{color:var(--text);border-color:var(--accent)}
.n button.tag.own{color:var(--accent)}
.n button.tag.guess{border-style:dashed}
.n.dev .dot.load{background:none;border:1.5px solid var(--faint)}
.n .tag.proto{border:0;padding:0 2px}
#t.narrow .n.dev{flex-wrap:wrap;gap:0 6px;align-content:center}
#t.narrow .n.dev .nm{flex:1}
#t.narrow .n.dev .tags{flex:0 0 100%;padding-left:36px;height:20px;overflow-x:auto}
.key{color:var(--muted);font-size:12px;display:flex;gap:4px 14px;flex-wrap:wrap;margin:0 0 .7rem}
.key .tag{font-size:11px;border:1px solid var(--line);border-radius:9px;padding:0 7px}
.key .own{color:var(--accent)}.key .guess{border-style:dashed}
.none{color:var(--muted);padding:12px 0}.dim{color:var(--muted)}
__HISTCSS__
__THEME__</style>
<h1>Tree</h1><div id=sum>loading…</div>
<div class=bar>
 <span class=seg id=by role=group aria-label="branch by"><button class=btn data-by=room>By room</button><button class=btn data-by=app>By app</button><button class=btn data-by=type>By type</button><button class=btn data-by=hub>By hub</button></span>
 <label>then <select id=then></select></label>
 <span class=spacer></span>
 <button class=btn id=xall type=button>Expand all</button><button class=btn id=call type=button>Collapse all</button>
</div>
<div class=bar>
 <input id=q type=search placeholder="Search name, app, IP, hub…" aria-label="Search devices">
 <select id=fapp aria-label="filter by app"></select><select id=ftype aria-label="filter by type"></select>
 <select id=froom aria-label="filter by room"></select><select id=fhub aria-label="filter by hub"></select>
 <label id=sl hidden><input type=checkbox id=sense> Appliances Sense detects</label>
 <button class=btn id=clr type=button hidden>Clear filters</button>
</div>
<div class=key><span><span class="tag own">app</span> its own app</span><span><span class="tag own guess">app</span> a guess</span><span><span class=tag>app</span> also in this app</span><span><i>italic</i> on another branch, shown here under its hub</span><span>○ found by Sense, not a networked device</span></div>
<div id=t></div>
<dialog id=hv><div id=hvb></div></dialog>
<script>
const WRITABLE=__WRITABLE__;
const $=id=>document.getElementById(id);
__HISTJS__
__TREEJS__
// ---- the view: its whole state is in the address, so any view can be
// bookmarked (tree?by=type&type=light&then=app) and Back undoes a jump ----
let B=null,board=null,raw='',S,open=new Map(),all=null,nodes=[];
const FK=['app','type','room','hub'];
function readUrl(){const p=new URLSearchParams(location.search),f=FK.find(k=>p.has(k));
 const by=p.get('by');
 S={sense:p.get('sense')!='0',by:DIMS[by]||by=='hub'?by:f||'room',then:DIMS[p.get('then')]?p.get('then'):'',q:p.get('q')||'',F:{}};
 FK.forEach(k=>S.F[k]=p.has(k)?p.get(k):'*');$('q').value=S.q}
function go(ch,replace){Object.assign(S,ch);
 const p=new URLSearchParams({by:S.by});if(S.then)p.set('then',S.then);
 FK.forEach(k=>{if(S.F[k]!='*')p.set(k,S.F[k])});if(S.q)p.set('q',S.q);if(!S.sense)p.set('sense','0');
 history[replace?'replaceState':'pushState'](null,'',location.pathname+'?'+p);render()}
const reset=()=>{open=new Map();all=null};
addEventListener('popstate',()=>{readUrl();reset();render()});
const filtering=()=>S.q||FK.some(k=>S.F[k]!='*');
// With little to show, or one branch asked for, branches start open. Hubs
// and second-level branches always do.
function isOpen(n,depth,few){if(n.kind=='root')return true;
 if(open.has(n.key))return open.get(n.key);if(all!=null)return all;
 // a hub with a lot connected (the Sense monitor) waits for a click
 return n.kind=='dev'?n.kids.length<=12||few:depth>1||few}
function pick(sel,key,opts){const cur=S.F[key];
 if(!opts.some(([v])=>v==cur))opts.push([cur,cur]);
 fillSelect(sel,opts,cur);sel.classList.toggle('on',cur!='*')}
function controls(){
 document.querySelectorAll('#by .btn').forEach(b=>{const on=b.dataset.by==S.by;
  b.classList.toggle('on',on);b.setAttribute('aria-pressed',on)});
 const count=dim=>{const c={};B.devices.forEach(d=>DIMS[dim].of(B,d).forEach(k=>c[k]=(c[k]||0)+1));return c};
 for(const [dim,word] of [['app','apps'],['type','types'],['room','rooms']]){const c=count(dim);
  pick($('f'+dim),dim,[['*','All '+word],...DIMS[dim].order(B).filter(k=>c[k]).map(k=>[k,`${dimName(B,dim,k)} (${c[k]})`]),
   ...(c['']?[['',`${DIMS[dim].none} (${c['']})`]]:[])])}
 pick($('fhub'),'hub',[['*','All hubs'],...B.devices.filter(d=>d.linked.length).sort(byLabel)
  .map(d=>[d.id,`${label(d)} (${d.linked.length})`]),['','Not through a hub']]);
 $('then').innerHTML='<option value="">nothing</option>'+Object.keys(DIMS).filter(k=>k!=S.by)
  .map(k=>`<option value=${k}>${k}</option>`).join('');
 $('then').value=S.then==S.by?'':S.then;
 $('sl').hidden=!(board.sense||[]).length;$('sense').checked=S.sense;
 $('clr').hidden=!filtering()}
function devHtml(n,isO){const d=n.d;
 const shows=k=>n.key.includes('/'+k+':');          // already said by the branch it is on
 const tags=[];
 if(d.unidentified)tags.push('<span class="tag proto">not identified yet</span>');
 if(n.under&&d.protocol)tags.push(`<span class="tag proto">${esc(((B.protocols||[]).find(p=>p.key==d.protocol)||{}).label||d.protocol)}</span>`);
 const tag=(dim,v,txt,cls,tip)=>tags.push(`<button class="tag ${cls||''}" data-dim=${dim} data-val="${esc(v)}" title="${esc(tip)}">${esc(txt)}</button>`);
 d.in_apps.forEach(k=>{const nm=dimName(B,'app',k),as=(d.apps||{})[k]||Object.entries(d.apps||{})
   .filter(([p])=>k=='smartlife'&&p=='tuya').map(x=>x[1])[0];
  const own=k==d.app;
  if((n.key+'/').includes('/app:'+k+'/')&&!n.ctx&&!(own&&!d.app_set))return;   // the branch says it
  tag('app',k,nm,own?'own'+(d.app_set?'':' guess'):'',
   (own?(d.app_set?'its own app':'its own app (a guess)'):'also in this app')+(as?`, which calls it “${as}”`:'')+`. Click for everything in ${nm}`)});
 if(B.types.includes(d.type)&&(!shows('type')||n.ctx))tag('type',d.type,nice(d.type),'','Click for every '+nice(d.type));
 if(d.room&&(!shows('room')||n.ctx))tag('room',d.room,'⌂ '+d.room,'','Click for everything in '+d.room);
 if(d.via_id&&!n.under){const u=B.devices.find(x=>x.id==d.via_id),nm=u?label(u):d.via;
  tag('hub',d.via_id,'via '+nm,'','Click for everything through '+nm)}
 const car=n.kids.length?`<button class=car data-tg aria-expanded=${isO} aria-label="${n.kids.length} connected to ${esc(label(d))}">${isO?'▾':'▸'}</button>`:'<span class=car></span>';
 return `${car}${d.load?'<span class="dot load" title="found by Sense from its power use; not a networked device"></span>'
   :`${statusDot(d.status,d.status||'status unknown')}`}`+
  `<button class=nm data-dev title="${esc([label(d),d.seen_as,d.ip,...(d.macs||[])].filter(Boolean).join(' · '))}">${esc(label(d))}</button>`+
  (n.kids.length?`<span class=ct title="connected through it">⇄ ${n.kids.length}</span>`:'')+`<span class=tags>${tags.join('')}</span>`}
function groupHtml(n,isO){
 const a=n.dim=='app'&&B.apps.find(x=>x.key==n.val);
 const portal=a&&/^https?:/.test(a.portal||'')?`<a class=portal href="${esc(a.portal)}" target=_blank rel=noopener title="open ${esc(a.label)}">↗</a>`:'';
 return `<button class=tg data-tg aria-expanded=${isO} title="${esc(n.name)}"><span class=car>${isO?'▾':'▸'}</span><span class=nm>${esc(n.name)}</span>`+
  (n.off?`<span class=off>${n.off} offline</span>`:'')+`<span class=ct>${n.n}</span></button>${portal}`}
// Wide: branches run left to right, a parent level with its first child.
// Narrow (a phone): everything is indented under its parent. What connects
// through a hub is always indented under the hub.
function render(){
 if(!board)return;B=S.sense?withSense(board):board;controls();
 const tree=buildTree(B,S),W=$('t').clientWidth,narrow=W<760;
 const groups=tree.kids.filter(k=>k.kind=='group');
 const few=groups.length<=2&&S.by!='hub'||tree.n<=40||S.F.hub&&S.F.hub!='*';
 const GW=Math.min(narrow?W-20:256,W-20),GAP=34,H=30,DH=narrow?50:30,MIN=narrow?250:440;
 nodes=[];const paths=[];let y=4,maxW=W;
 const place=(n,x,depth,parent)=>{
  const h=n.kind=='dev'?DH:H,w=n.kind=='root'?70:n.kind=='group'?GW:Math.max(MIN,W-x-2);
  Object.assign(n,{x,y,w,h,parent,o:n.kids.length>0&&isOpen(n,depth,few)});
  nodes.push(n);maxW=Math.max(maxW,x+w);
  if(!n.o){y+=h+4;return}
  const side=!narrow&&n.kind!='dev';
  if(!side)y+=h+4;
  n.kids.forEach(k=>{const kx=side?x+w+GAP:x+(narrow?18:26);
   place(k,kx,depth+1,n);
   const cy=k.y+k.h/2,cls=n.kind=='dev'?'link':'';let p;
   const to=kx+(k.kind!='dev'?0:k.kids.length?4:24);   // a device with no ▸ gets its line up to its dot
   if(side){const mx=x+w+GAP/2,py=n.y+n.h/2;
    p=Math.abs(cy-py)<1?`M${x+w} ${py}H${to}`:`M${x+w} ${py}H${mx-6}q6 0 6 6V${cy-6}q0 6 6 6H${to}`}
   else{const tx=x+(n.kind=='dev'?14:12);p=`M${tx} ${n.y+n.h-(n.kind=='dev'?7:0)}V${cy-6}q0 6 6 6H${to}`}
   paths.push(`<path class="${cls}" data-i=${nodes.indexOf(k)} d="${p}"></path>`)});
  if(n.kind=='group')y+=6};
 place(tree,0,0,null);
 const act=document.activeElement,keep=act&&$('t').contains(act)&&act.closest('.n');
 const fk=keep&&nodesKey(keep),fs=keep&&(act.matches('[data-tg]')?'[data-tg]':act.matches('[data-dev]')?'[data-dev]':'');
 $('t').className=narrow?'narrow':'';
 $('t').style.height=y+20+'px';
 $('t').innerHTML=tree.n?`<svg width=${maxW} height=${y} aria-hidden=true>${paths.join('')}</svg>`+nodes.map((n,i)=>
  `<div class="n ${n.kind}${n.ctx?' ctx':''}" data-i=${i} data-key="${esc(n.key)}" style="left:${n.x}px;top:${n.y}px;width:${n.w}px;height:${n.h}px">`+
  (n.kind=='root'?'⌂ Home':n.kind=='group'?groupHtml(n,n.o):devHtml(n,n.o))+'</div>').join('')
  :'<div class=none>No devices match.</div>';
 if(fk!=null&&fs){const el=[...$('t').querySelectorAll('.n')].find(e=>nodesKey(e)==fk);
  const b=el&&el.querySelector(fs);if(b)b.focus({preventScroll:true})}
 const hubs=board.devices.filter(d=>d.linked.length).length,ln=board.devices.filter(d=>d.via_id).length;
 const nl=B.devices.length-board.devices.length;
 $('sum').textContent=(filtering()?`${tree.n} of ${B.devices.length} shown · `:'')+`${board.devices.length} devices`+
  (nl?` + ${nl} appliances Sense detects`:'')+` · ${ln} linked through ${hubs} hubs`+(S.by=='app'?' · a device shows under every app that has it':'')}
const nodesKey=el=>el.dataset.key;
// Point at a device: light the way back to Home, its hub, and its other places.
function hot(el){$('t').querySelectorAll('.hot').forEach(x=>x.classList.remove('hot'));
 const n=el&&nodes[el.dataset.i];if(!n)return;
 for(let p=n;p;p=p.parent){const e=$('t').querySelector(`path[data-i="${nodes.indexOf(p)}"]`);if(e)e.classList.add('hot')}
 if(n.kind=='dev')nodes.forEach((m,i)=>{if(m.kind=='dev'&&(m.d.id==n.d.id||m.d.id==n.d.via_id))
  $('t').querySelector(`.n[data-i="${i}"]`).classList.add('hot')})}
$('t').addEventListener('mouseover',e=>hot(e.target.closest('.n')));
$('t').addEventListener('mouseleave',()=>hot(null));
$('t').addEventListener('focusin',e=>hot(e.target.closest('.n')));
$('t').addEventListener('click',e=>{const el=e.target.closest('.n');if(!el)return;const n=nodes[el.dataset.i];
 const tag=e.target.closest('button.tag');
 if(tag){const k=tag.dataset.dim,F={app:'*',type:'*',room:'*',hub:'*',[k]:tag.dataset.val};
  reset();$('q').value='';go({by:k,then:S.then==k?'':S.then,q:'',F});scrollTo(0,0);return}
 if(e.target.closest('[data-tg]')){open.set(n.key,!n.o);render();return}
 if(e.target.closest('[data-dev]')){const i=boardInfo(n.d,B);
  if(n.d.load){i.board='';i.status='defunct';   // a grey dot: no online status
   i.nomac='Sense found this appliance from its power use. It is not a networked device, so it has no online history and is not in the inventory. Its name comes from the Sense app and its room from Home Assistant.'}
  showHistory(i)}});
$('by').addEventListener('click',e=>{const b=e.target.closest('[data-by]');if(!b||b.dataset.by==S.by)return;
 reset();go({by:b.dataset.by,then:S.then==b.dataset.by?'':S.then})});
$('then').onchange=e=>{reset();go({then:e.target.value})};
// Choosing an app, type, room or hub also branches by it: that is the view asked for.
for(const k of FK)$('f'+k).onchange=e=>{const v=e.target.value;reset();
 go({F:{...S.F,[k]:v},...(v!='*'?{by:k,then:S.then==k?'':S.then}:{})})};
let qt;$('q').addEventListener('input',()=>{clearTimeout(qt);qt=setTimeout(()=>{reset();go({q:$('q').value.trim()},true)},150)});
$('sense').onchange=e=>{reset();go({sense:e.target.checked})};
$('clr').onclick=()=>{reset();$('q').value='';go({q:'',F:{app:'*',type:'*',room:'*',hub:'*'}})};
$('xall').onclick=()=>{open=new Map();all=true;render()};
$('call').onclick=()=>{open=new Map();all=false;render()};
let lastW=innerWidth;addEventListener('resize',()=>{if(innerWidth!=lastW){lastW=innerWidth;render()}});
const onDeviceChange=()=>load();
const load=live(async last=>{const txt=await getText('api/board');
 if(last()&&txt!=raw){board=JSON.parse(txt);raw=txt;render()}});
readUrl();load();poll(load,15000)</script>"""

# On every page, before its own script (render_page puts it in): the helpers
# the pages share, so that each says and shows the same thing.
_SHARED_JS = r"""function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
// A device's status: online, offline, or grey for gone (defunct) and unknown.
const statusColor=s=>s=='online'?'var(--good)':s=='offline'?'var(--fair)':'var(--faint)';
const statusDot=(s,tip)=>`<span class=dot style="background:${statusColor(s)}"${tip?` title="${esc(tip)}"`:''}></span>`;
// At or below its alert level, or silent for so long that it has likely run out.
const batteryLow=s=>!!s.possibly_dead||(s.pct!=null&&s.pct<=(s.threshold||20));
// Reads and writes of the API. Paths are relative, so the pages also work
// under a reverse proxy's prefix. Both throw an Error that says why, in the
// server's own words when it gave any (a 403's reason, for one).
async function getText(path){let r;
 try{r=await fetch(path)}catch(e){throw new Error('no answer: the server is away, or your sign-in has expired')}
 if(!r.ok)throw new Error('the server answered '+r.status+' to '+path.split('?')[0]);return r.text()}
async function getJSON(path){const t=await getText(path);
 try{return JSON.parse(t)}catch(e){throw new Error('the answer made no sense; your sign-in may have expired')}}
async function postJSON(path,body){let r;
 try{r=await fetch(path.replace(/^\//,''),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})}
 catch(e){throw new Error('no answer: the server is away, or your sign-in has expired')}
 const j=await r.json().catch(()=>({}));if(!r.ok)throw new Error(j.error||'the server answered '+r.status+' to '+path);return j}
// A message over the page (or over the open dialog): news goes by itself, a
// failure stays until it is clicked. Not alert(), which embedded browsers
// block without a word.
let sayT;function say(text,bad){let e=document.getElementById('toast');
 if(!e){e=document.createElement('div');e.id='toast';e.title='click to close';e.onclick=()=>{e.hidden=true}}
 (document.querySelector('dialog[open]')||document.body).append(e);
 e.setAttribute('role',bad?'alert':'status');e.className=bad?'bad':'';e.textContent=text;e.hidden=!text;
 clearTimeout(sayT);if(!bad)sayT=setTimeout(()=>{e.hidden=true},6000)}
// A write that reports its own failure: its answer, or null.
async function attempt(what,path,body){
 try{return await postJSON(path,body)}catch(e){say(what+': '+e.message,true);return null}}
// live(f): a page's refresh. f(last) fetches and draws; last() is false once
// a newer refresh has begun, and then its answer is old news. A failure is a
// line under the header that says since when the page is out of date.
function live(f){let n=0,ok=null;
 return async()=>{const me=++n,last=()=>me==n;
  try{await f(last);if(last()){ok=new Date();stale('')}}
  catch(e){console.error(e);if(last())stale("Couldn't refresh: "+e.message+'.'+
   (ok?' Showing '+ok.toTimeString().slice(0,5)+'.':''))}}}
function stale(text){let e=document.getElementById('stale');
 if(!e){if(!text)return;e=document.createElement('div');e.id='stale';e.setAttribute('role','status');
  document.querySelector('header.top').after(e)}
 e.hidden=!text;if(text){e.textContent=text+' ';const a=document.createElement('a');
  a.href=location.href;a.textContent='Reload the page';a.onclick=ev=>{ev.preventDefault();location.reload()};e.append(a)}}
// poll(f, ms): refresh while somebody is looking. A tab that comes back into
// view after missing some refreshes at once.
function poll(f,ms){let at=Date.now();const go=()=>{at=Date.now();f()};
 setInterval(()=>{if(!document.hidden)go()},ms);
 document.addEventListener('visibilitychange',()=>{if(!document.hidden&&Date.now()-at>=ms)go()})}
// A select's options ([value, label]), rebuilt only when they changed, with
// the choice kept; one that is gone falls back to the first.
function fillSelect(sel,opts,val){const html=opts.map(([v,t])=>`<option value="${esc(v)}">${esc(t)}</option>`).join('');
 const was=val??sel.value;if(sel.dataset.h!==html){sel.innerHTML=html;sel.dataset.h=html}
 sel.value=was;if(sel.selectedIndex<0)sel.selectedIndex=0;return sel.value}
function seenAt(s){if(!s)return '';
 const t=new Date(s.length>10?s:s+'T00:00:00'),n=new Date();
 const day=x=>new Date(x.getFullYear(),x.getMonth(),x.getDate()).getTime();
 const dd=Math.round((day(n)-day(t))/864e5),hm=s.length>10?' '+s.slice(11,16):'';
 if(dd==0)return 'today'+hm;if(dd==1)return 'yesterday'+hm;
 return t.toLocaleDateString(undefined,{month:'short',day:'numeric'})+
  (t.getFullYear()!=n.getFullYear()?' '+t.getFullYear():'')+hm+(dd<60?` (${dd}d ago)`:'')}
// A day, past or coming ('2027-09-19' -> 'Sep 19 2027', 'today', 'tomorrow'),
// for dates with no time of day: battery changes and when one is due.
function dayAt(s){if(!s)return '';s=String(s).slice(0,10);
 const t=new Date(s+'T00:00:00'),n=new Date();if(isNaN(t))return s;
 const dd=Math.round((new Date(n.getFullYear(),n.getMonth(),n.getDate())-t)/864e5);
 if(dd==0)return 'today';if(dd==1)return 'yesterday';if(dd==-1)return 'tomorrow';
 return t.toLocaleDateString(undefined,{month:'short',day:'numeric'})+(t.getFullYear()!=n.getFullYear()?' '+t.getFullYear():'')}
"""

# The device dialog (details + online history), shared by the Devices and
# Rooms pages: needs <dialog id=hv><div id=hvb></div></dialog>, esc() and seenAt().
_HISTORY_CSS = r"""#hv .haoff{color:var(--weak);font-weight:600}
dialog#hv{border-radius:12px;padding:0;width:min(52rem,calc(100vw - 32px));max-height:calc(100vh - 48px)}
#hv .hd{display:flex;gap:10px;align-items:flex-start;padding:14px 16px 10px;border-bottom:1px solid var(--line);
 position:sticky;top:0;background:var(--surface);z-index:1}
#hv .hd .t{flex:1;min-width:0}
#hv .hd b{font-size:1.05rem}
#hv .meta{color:var(--muted);font-size:12px;margin-top:2px;overflow-wrap:anywhere}
#hv .x{background:none;border:0;color:var(--muted);font-size:20px;line-height:1;cursor:pointer;padding:2px 6px}
#hv .x:hover{color:var(--text)}
#hv .x:focus{outline:none}#hv .x:focus-visible{outline:2px solid var(--accent);border-radius:6px}
#hv .bd{padding:12px 16px 16px}
#hv .tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(9rem,1fr));gap:8px;margin-bottom:14px}
#hv .tile{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:8px 10px}
#hv .tile .k{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.04em}
#hv .tile .v{font-size:1.15rem;font-weight:600;margin-top:2px;font-variant-numeric:tabular-nums}
#hv h3{font-size:.85rem;margin:14px 0 6px;color:var(--muted);font-weight:600}
.tl{display:grid;grid-template-columns:max-content 1fr;gap:3px 8px;align-items:center}
.tl .d{color:var(--muted);font-size:11px;text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.tl .r{position:relative;height:12px;border-radius:3px;background:var(--bg);
 background-image:linear-gradient(90deg,transparent calc(25% - 1px),var(--line) 25%,transparent calc(25% + 1px),
 transparent calc(50% - 1px),var(--line) 50%,transparent calc(50% + 1px),transparent calc(75% - 1px),var(--line) 75%,transparent calc(75% + 1px))}
.tl .r i{position:absolute;top:0;bottom:0;background:var(--accent);border-radius:2px;min-width:3px}
.tl .r i.brief{background:var(--accent-soft);box-shadow:0 0 0 1px var(--accent-soft)}
.tl .ax{grid-column:2;display:flex;justify-content:space-between;color:var(--faint);font-size:10px}
.evk{display:inline-block;border-radius:8px;padding:0 7px;font-size:11.5px;font-weight:600}
.evk.up{background:rgba(52,211,153,.15);color:var(--good)}
.evk.down{background:rgba(100,116,139,.2);color:var(--muted)}
.evk.new{background:rgba(45,212,191,.15);color:var(--accent)}
.evk.other{background:rgba(251,191,36,.12);color:var(--fair)}
#hv table td{white-space:nowrap}
#hv .none{color:var(--muted);padding:8px 0}
#hv .dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px;vertical-align:middle}
#hv dl.facts{display:grid;grid-template-columns:max-content 1fr;gap:4px 14px;margin:0 0 12px}
#hv dl.facts dt{color:var(--muted);align-self:center}
#hv dl.facts select,#hv dl.facts input{padding:3px 6px;border-radius:5px;max-width:100%}#hv dl.facts dd{margin:0;overflow-wrap:anywhere}
#hv .lkadd{margin-top:6px}#hv .lkadd input{width:14em}
#hv .macs{display:flex;gap:6px;flex-wrap:wrap;margin:0 0 10px}
#hv .mc{border:1px solid var(--line);border-radius:12px;padding:2px 9px;cursor:pointer;
 font:11.5px ui-monospace,Menlo,monospace;color:var(--muted)}
#hv .mc.on{background:var(--accent);color:var(--accent-ink);border-color:var(--accent)}
#hv .wrap{overflow-x:auto;border:1px solid var(--line);border-radius:6px}
#hv table{border-collapse:collapse;width:100%}
#hv th,#hv td{padding:4px 8px;border-bottom:1px solid var(--line);text-align:left}
#hv thead th{background:var(--surface-2);color:var(--muted);font-weight:600}
"""

_HISTORY_JS = r"""// ---- one device's history: online periods over 30 days, and its events ----
const pt=s=>s?new Date(s):null;           // 'YYYY-MM-DDTHH:MM:SS' = local time
const DAY=864e5;
function dur(ms){if(ms==null)return '—';const m=Math.round(ms/6e4);
 if(m<1)return '<1 min';if(m<60)return m+' min';const h=m/60;
 if(h<24)return (h<10?h.toFixed(1):Math.round(h))+' h';const d=h/24;return (d<10?d.toFixed(1):Math.round(d))+' days'}
const hm=d=>d.toTimeString().slice(0,5);
const dlabel=d=>d.toLocaleDateString(undefined,{weekday:'short',month:'short',day:'numeric'});
function evKind(e){return {back:['up','online'],online:['up','online'],join:['new','first seen'],
 leave:['down','offline'],offline:['down','offline'],update:['other','changed']}[e]||['other',e]}
function timeline(h){
 const now=pt(h.now),spans=h.spans.map(([a,b])=>[pt(a),b?pt(b):now]);
 let rows='';const day0=new Date(now);day0.setHours(0,0,0,0);
 for(let i=0;i<h.days;i++){
  const ds=new Date(day0.getTime()-i*DAY),de=new Date(ds.getTime()+DAY);
  let segs='';
  for(const [a,b] of spans){if(b<=ds||a>=de)continue;
   const s=Math.max(a,ds),e=Math.min(b,de),len=e-s;
   const brief=len<15*6e4?' brief':'';
   segs+=`<i class="${brief}" style="left:${((s-ds)/DAY*100).toFixed(3)}%;width:${(len/DAY*100).toFixed(3)}%" `+
    `title="${hm(new Date(s))}–${e>=now?'now':hm(new Date(e))} · ${dur(len)}"></i>`}
  rows+=`<div class=d>${esc(dlabel(ds))}</div><div class=r>${segs}</div>`}
 return `<div class=tl>${rows}<div class=ax><span>0:00</span><span>6:00</span><span>12:00</span><span>18:00</span><span>24:00</span></div></div>`}
function eventsTable(h){
 const evs=h.events.filter(e=>e.Event!='update'||e.IP);
 if(!evs.length)return '<div class=none>No events logged for this device.</div>';
 // a leave closes the visit opened by the next-older up event
 const rows=evs.slice(0,150).map((e,i)=>{const [k,l]=evKind(e.Event);let extra='';
  if(k=='down'){const up=evs.slice(i+1).find(x=>evKind(x.Event)[0]=='up'||x.Event=='join');
   if(up)extra='after '+dur(pt(e.Timestamp)-pt(up.Timestamp))}
  const t=pt(e.Timestamp);
  return `<tr><td>${esc(t?dlabel(t)+' '+hm(t):e.Timestamp)}</td><td><span class="evk ${k}">${esc(l)}</span></td>`+
   `<td>${esc(e.IP||'')}</td><td style=color:var(--muted)>${esc(extra)}</td></tr>`}).join('');
 return `<div class=wrap><table><thead><tr><th>When</th><th>Event</th><th>IP</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>`}
// One device in the #hv dialog: its details, then the online history of one
// of its MACs (chips switch between a wired and a Wi-Fi MAC).
// info: {title, status, meta:[..], facts:[[label, value]..], macs:[..], mac, nomac}
async function showHistory(info,mac){
 const macs=info.macs||[];mac=mac||info.mac||macs[0]||'';
 const head=`<div class=hd><div class=t><b>${statusDot(info.status)}${esc(info.title)}</b>`+
  `<div class=meta>${esc((info.meta||[]).filter(Boolean).join(' · '))}</div></div>`+
  `<button class=x id=hvx aria-label=close>&times;</button></div>`;
 const facts=(info.facts||[]).filter(f=>f[1]).map(([k,v])=>`<dt>${esc(k)}</dt><dd>${v}</dd>`).join('');
 const pick=macs.length>1?`<div class=macs>${macs.map(m=>
  `<span class="mc${m==mac?' on':''}" data-mac="${esc(m)}">${esc(m)}</span>`).join('')}</div>`:'';
 hvb.innerHTML=head+`<div class=bd>${facts?`<dl class=facts>${facts}</dl>`:''}`+
  (info.board?`<dl class=facts id=hved><dt>Room</dt><dd><span class=dim>…</span></dd></dl>`:'')+
  (info.device?`<dl class=facts><dt>Owner</dt><dd id=hvown><span class=dim>…</span></dd></dl>`:'')+
  `<div id=hvha></div>${pick}`+
  `<div id=hvh><div class=none>${mac?'loading…':esc(info.nomac||'No network address of its own, so no online history.')}</div></div></div>`;
 if(!hv.open)hv.showModal();hvx.onclick=()=>hv.close();
 hvb.querySelectorAll('.macs .mc').forEach(c=>c.onclick=()=>showHistory(info,c.dataset.mac));
 if(info.board)deviceEditor(info);
 if(info.device)ownerPicker(info);
 // this dialog's own place for it: another device may be open by the time it answers
 const hbox=document.getElementById('hvha');
 if(!mac){if(info.title)getJSON('api/ha-device?name='+encodeURIComponent(info.device||info.title))
  .then(j=>haBlock(j.ha,hbox)).catch(()=>{});return}
 const box=document.getElementById('hvh');
 let h;try{h=await getJSON('api/history?mac='+encodeURIComponent(mac))}
 catch(e){box.innerHTML='<div class=none>History is kept on the home dashboard; it isn’t in this copy.</div>';return}
 haBlock(h.ha,hbox);
 const st=h.stats;
 const tiles=[['Online, '+h.days+' days',st.online_pct+'%'],['Visits',st.visits],
  ['Typical visit',dur(st.median_visit_s==null?null:st.median_visit_s*1000)],
  ['Last seen',h.status=='online'?'now':(seenAt(h.last_seen_at||h.last_seen)||'—')],
  ['First seen',(h.first_seen||'—').slice(0,10)]]
  .map(([k,v])=>`<div class=tile><div class=k>${esc(k)}</div><div class=v>${esc(v)}</div></div>`).join('');
 box.innerHTML=`<div class=tiles>${tiles}</div>`+
  `<h3>Online, last ${h.days} days</h3>${timeline(h)}`+
  (h.signal&&h.signal.length>1?`<h3>Wi-Fi signal, last ${h.days} days</h3>${signalChart(h)}`:'')+
  `<h3>Events</h3>${eventsTable(h)}`}
// What Home Assistant knows about it: maker, model, firmware, the hub it is
// reached through, and whether HA can reach it now (the only online signal
// for a Zigbee, Bluetooth or cloud device with no network address).
function haBlock(d,box){if(!box||!d)return;
 const reach=d.available?'reachable':`<span class=haoff>unavailable</span>${d.changed?' since '+esc(seenAt(d.changed)||d.changed.slice(0,16)):''}`;
 const rows=[['Maker / model',[d.manufacturer,d.model].filter(Boolean).map(esc).join(' · ')],
  ['Firmware',esc([d.firmware,d.hardware&&'hw '+d.hardware].filter(Boolean).join(' · '))],
  ['Connected via',esc(d.via)],
  ['Home Assistant',`${reach} · ${esc(d.integration)}`+(d.unavailable&&d.available?` · ${d.unavailable} of ${d.entities} entities unavailable`:'')]];
 box.innerHTML=`<dl class=facts>${rows.filter(r=>r[1]).map(([k,v])=>`<dt>${esc(k)}</dt><dd>${v}</dd>`).join('')}</dl>`}
// The #hv dialog's info for one /api/board device (opening a hub's or a
// connected device's card from another card).
function boardInfo(x,G){const lbl=x.name||x.device||x.seen_as||'Unknown device';
 return {title:lbl,status:x.status,device:x.device||'',board:x.id,
  meta:[x.type&&x.type!='TODO'?x.type.replace(/_/g,' '):'',x.room?'⌂ '+x.room:'no room'],
  facts:[['IP',esc(x.ip||'')]],macs:x.macs||[],mac:x.last_mac,
  nomac:x.via&&!x.device?`It has no MAC or IP of its own; it reaches the network through ${x.via}`+
   (x.hub_ip?` (${x.hub_ip})`:'')+'.':''}}
// The "connects via" choices: none, the hubs, then every other networked device.
function viaOptions(G,d){const lbl=x=>x.name||x.device;
 const hubs=(G.hubs||[]).filter(id=>id!=d.id),net=G.devices.filter(x=>x.device&&!x.unnamed&&x.id!=d.id&&!hubs.includes(x.id))
  .sort((a,b)=>lbl(a).localeCompare(lbl(b)));
 const name=id=>{const x=G.devices.find(y=>y.id==id);return x?(x.name&&x.name!=x.device?`${x.name} (${x.device})`:x.device):id};
 const out=[['','Not linked to a hub']];
 if(d.via&&!hubs.includes(d.via)&&!net.some(x=>x.device==d.via))out.push([d.via,d.via]);
 if(hubs.length){out.push([null,null,'Hubs']);hubs.forEach(id=>{const x=G.devices.find(y=>y.id==id);out.push([x?x.device:id,name(id)])});out.push([null])}
 if(net.length){out.push([null,null,'Other devices']);net.forEach(x=>out.push([x.device,name(x.id)]));out.push([null])}
 return out}
// Its name, room, type and app (the Rooms board's own calls): editors change them here.
async function deviceEditor(info,note){const box=document.getElementById('hved');if(!box)return;
 let G;try{G=await getJSON('api/board')}catch(e){box.remove();return}
 const d=G.devices.find(x=>x.id==info.board);if(!d){box.remove();return}
 const tyl=t=>(!t||t=='TODO')?'TODO':t.replace(/_/g,' '),apps=G.apps||[];
 const appl=k=>k?((apps.find(a=>a.key==k)||{}).label||k):'No app';
 const cur=d.name||d.device||'';
 // How it connects: the hub it goes through and the protocol, and for a
 // hub, what connects through it (some with a MAC of their own, some none).
 const prl=k=>k?((G.protocols||[]).find(p=>p.key==k)||{}).label||k:'';
 const byId=id=>G.devices.find(x=>x.id==id);
 const devLink=(id,txt)=>`<a href=# data-open="${esc(id)}">${esc(txt)}</a>`;
 const viaTxt=d.via?(d.via_id?devLink(d.via_id,d.via):esc(d.via))+(d.protocol?' · '+esc(prl(d.protocol)):''):'';
 const isHub=(d.linked||[]).length||(G.hubs||[]).includes(d.id);
 const conn=(d.linked||[]).map(x=>`<div>${statusDot(x.status)}${devLink(x.id,x.name)}`+
  `<span class=dim>${[x.protocol?prl(x.protocol):'',x.own_mac?'own MAC':'no MAC'].filter(Boolean).map(t=>' · '+esc(t)).join('')}</span></div>`).join('');
 const addForm=WRITABLE&&d.device&&!d.unnamed?`<div class=lkadd><input data-f=lkname maxlength=30 placeholder="add a device with no MAC (name)"> `+
  `<select data-f=lkproto><option value="">protocol?</option>${(G.protocols||[]).map(p=>`<option value="${esc(p.key)}">${esc(p.label)}</option>`).join('')}</select> `+
  `<button class=btn data-f=lkadd type=button>Add</button></div>`:'';
 const connRows=isHub||conn?`<dt>Connected devices</dt><dd>${conn||'<span class=dim>none yet</span>'}${addForm}</dd>`:'';
 const wire=()=>{box.querySelectorAll('[data-open]').forEach(a=>a.onclick=e=>{e.preventDefault();
  const x=byId(a.dataset.open);if(x)showHistory(boardInfo(x,G))})};
 if(!WRITABLE){box.innerHTML=`<dt>Name</dt><dd>${esc(cur||'(unnamed)')}</dd><dt>Room</dt><dd>${esc(d.room||'Unassigned')}</dd>`+
  `<dt>Type</dt><dd>${esc(tyl(d.type))}</dd><dt>App</dt><dd>${esc(appl(d.app))}</dd>`+
  (viaTxt?`<dt>Connects via</dt><dd>${viaTxt}</dd>`:'')+connRows;wire();return}
 const opt=(v,l,c)=>`<option value="${esc(v)}"${v==c?' selected':''}>${esc(l)}</option>`;
 box.innerHTML=`<dt>Name</dt><dd><input data-f=name value="${esc(cur)}" maxlength=64 placeholder="give it a name"> `+
  `<button class=btn data-f=save type=button>${cur?'Rename':'Name it'}</button></dd>`+
  (d.unnamed?'<dt></dt><dd class=dim>Name it first; then it can go in a room.</dd>':
  `<dt>Room</dt><dd><select data-f=room>${opt('','Unassigned',d.room||'')}${G.rooms.map(r=>opt(r,r,d.room)).join('')}</select></dd>`+
  `<dt>Type</dt><dd><select data-f=type>${opt('','TODO',d.type=='TODO'?'':d.type)}${G.types.map(t=>opt(t,tyl(t),d.type)).join('')}</select></dd>`+
  `<dt>App</dt><dd><select data-f=app>${opt('','No app',d.app||'')}${apps.map(a=>opt(a.key,a.label,d.app)).join('')}</select>`+
  `${d.app&&!d.app_set?' <span class=dim>(guessed)</span>':''}</dd>`+
  `<dt>Connects via</dt><dd><select data-f=via>${viaOptions(G,d).map(([v,l,grp])=>grp?`<optgroup label="${esc(grp)}">`:v==null?'</optgroup>':opt(v,l,d.via||'')).join('')}</select>`+
  ` <select data-f=proto aria-label=protocol>${opt('','Protocol: not set',d.protocol||'')}${(G.protocols||[]).map(p=>opt(p.key,p.label,d.protocol)).join('')}</select>`+
  `${d.via&&!d.device?'<div class=dim>No MAC of its own: it shows its hub’s status.</div>':''}</dd>`+connRows)+
  `<dt></dt><dd class=dim id=hvsay></dd>`;
 wire();
 const tell=t=>{const e=document.getElementById('hvsay');if(e)e.textContent=t};
 if(note)tell(note);
 const send=async(path,body,done)=>{tell('saving…');
  try{const j=await postJSON(path,body);
   j.note=done+(j.warnings&&j.warnings.length?' · '+j.warnings.join('; '):'');tell(j.note);
   if(typeof onDeviceChange=='function')onDeviceChange();return j}
  catch(e){tell('Failed: '+e.message);return null}};
 const on=(f,fn)=>{const el=box.querySelector(`[data-f=${f}]`);if(el)el.addEventListener('change',()=>fn(el.value))};
 on('room',v=>send('/api/room',{id:d.id,room:v},'Moved to '+(v||'Unassigned')));
 on('type',v=>send('/api/type',{id:d.id,type:v},'Type: '+tyl(v)));
 on('app',v=>send('/api/app',{id:d.id,app:v||'none'},'App: '+appl(v)));
 const lk=()=>({id:d.id,via:box.querySelector('[data-f=via]').value,protocol:box.querySelector('[data-f=proto]').value});
 on('via',v=>send('/api/link',lk(),v?'Connects via '+v:'Not linked to a hub'));
 on('proto',v=>send('/api/link',lk(),'Protocol: '+(prl(v)||'not set')));
 const lb=box.querySelector('[data-f=lkadd]');
 if(lb)lb.onclick=async()=>{const nm=box.querySelector('[data-f=lkname]').value.trim();if(!nm)return;
  const j=await send('/api/link-add',{name:nm,via:d.device,protocol:box.querySelector('[data-f=lkproto]').value,room:d.room||''},
   `Added '${nm}', connected via ${d.device}`);if(j)setTimeout(()=>deviceEditor(info,j.note),300)};
 const inp=box.querySelector('[data-f=name]'),btn=box.querySelector('[data-f=save]');
 const rename=async()=>{const name=inp.value.trim();if(!name||name==cur)return;
  const j=await send('/api/rename',{id:d.id,name},'Renamed');if(!j)return;
  info.board=j.id;if(!j.id.startsWith('name:'))info.device=j.id;info.title=name;
  const t=hvb.querySelector('.hd b');if(t)t.innerHTML=statusDot(info.status)+esc(name);
  deviceEditor(info,j.note);if(info.device)ownerPicker(info)};      // drawn anew: keep what was said
 btn.onclick=rename;inp.addEventListener('keydown',e=>{if(e.key=='Enter')rename()})}
// Who the device belongs to (People): editors pick a person, nobody, or a new one.
async function ownerPicker(info){const box=document.getElementById('hvown');if(!box)return;
 let P=[];try{P=await getJSON('api/people')}catch(e){}
 const own=(P.find(p=>p.devices.some(d=>d.device==info.device))||{}).person||'';
 if(!WRITABLE){box.textContent=own||'nobody';return}
 box.innerHTML=`<select aria-label="owner of ${esc(info.device)}"><option value="">nobody</option>`+
  P.map(p=>`<option${p.person==own?' selected':''}>${esc(p.person)}</option>`).join('')+
  `<option value="+">New person…</option></select> <span class=dim id=hvowns></span>`;
 const sel=box.querySelector('select'),tell=t=>{const e=document.getElementById('hvowns');if(e)e.textContent=t};
 sel.onchange=async()=>{let who=sel.value;
  if(who=='+'){who=(prompt('Name of the new person:')||'').trim();if(!who){sel.value=own;return}}
  const body=who?{action:'assign',person:who,device:info.device}:{action:'unassign',device:info.device};
  if(!who&&!own)return;
  try{await postJSON('/api/person',body)}catch(e){tell('Failed: '+e.message);sel.value=own;return}
  tell(who?'saved: '+who:'saved');if(typeof onDeviceChange=='function')onDeviceChange();
  ownerPicker(info)}}
// Signal over time (gateway reads): a line, with bands for good / fair / weak.
function signalChart(h){
 const pts=h.signal.map(([t,v])=>[pt(t),v]),t0=pt(h.start),t1=pt(h.now),W=600,H=110,pad=4;
 const lo=Math.min(-90,...pts.map(p=>p[1])),hi=Math.max(-40,...pts.map(p=>p[1]));
 const x=t=>pad+(t-t0)/(t1-t0)*(W-2*pad),y=v=>pad+(hi-v)/(hi-lo)*(H-2*pad);
 const band=(a,b,c)=>`<rect x=0 width=${W} y=${y(Math.min(a,hi))} height=${Math.max(0,y(Math.max(b,lo))-y(Math.min(a,hi)))} fill="${c}" opacity=.08></rect>`;
 const line=pts.map((p,i)=>(i?'L':'M')+x(p[0]).toFixed(1)+' '+y(p[1]).toFixed(1)).join(' ');
 const vals=pts.map(p=>p[1]),avg=Math.round(vals.reduce((a,b)=>a+b,0)/vals.length);
 const last=pts[pts.length-1];
 return `<svg viewBox="0 0 ${W} ${H}" width=100% height=${H} preserveAspectRatio=none role=img `+
  `aria-label="signal from ${Math.min(...vals)} to ${Math.max(...vals)} dBm">`+
  band(hi,-67,'var(--good)')+band(-67,-75,'var(--fair)')+band(-75,lo,'var(--weak)')+
  `<path d="${line}" fill=none stroke="var(--accent)" stroke-width=1.6 vector-effect=non-scaling-stroke></path></svg>`+
  `<div class=meta>now ${last[1]} dBm · average ${avg} · worst ${Math.min(...vals)} · best ${Math.max(...vals)} `+
  `(${vals.length} readings; above −67 is good, below −75 weak)</div>`}
hv.addEventListener('click',e=>{if(e.target===hv)hv.close()});
"""


# Battery changes and levels (battery.py). Same look as _DASHBOARD.
_BATTERY_PAGE = """<!doctype html><meta charset=utf-8><title>netinventory batteries</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
:root{--head:var(--surface-2)}
*{box-sizing:border-box}
body{font:13px system-ui;margin:1rem;color:var(--text)}
h1{font-size:1.2rem;margin:.2rem 0}h2{font-size:1rem;margin:1.2rem 0 .4rem}
#sum{color:var(--muted);margin:.2rem 0 .6rem}
.bar{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:.5rem}
input,select,textarea{padding:5px 8px;font:13px system-ui;border:1px solid var(--line);border-radius:6px}
.spacer{flex:1}
.btn{border:1px solid var(--line);border-radius:6px;padding:4px 9px;background:var(--surface);cursor:pointer;color:inherit;text-decoration:none}
.btn.pri{background:var(--head);color:var(--text);border-color:var(--head)}
.wrap{overflow-x:auto;border:1px solid var(--line);border-radius:6px}
table{border-collapse:collapse;width:100%}
th,td{padding:4px 8px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
thead th{background:var(--head);color:var(--text);position:sticky;top:0}
tbody tr:hover{background:var(--hover)}
td.notes{white-space:normal;min-width:16rem}
.lvl{display:inline-block;width:70px;height:9px;background:var(--line);border-radius:5px;vertical-align:middle;margin-right:6px;overflow:hidden}
.lvl i{display:block;height:100%}
.low{color:var(--weak);font-weight:600}.due{color:var(--fair)}
.pill{background:var(--surface-2);border-radius:8px;padding:1px 6px;font-size:12px}
.auto{background:var(--warn-bg)}
.edit{cursor:pointer;opacity:.4;margin-left:4px}.edit:hover{opacity:1}
#form,.dform{display:none;border:1px solid var(--line);border-radius:8px;padding:10px;margin:.5rem 0;background:var(--surface);max-width:44rem}
#form label,.dform label{display:flex;flex-direction:column;gap:2px;font-size:12px;color:var(--muted)}
#form .row,.dform .row{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:8px}
#form .row>label,.dform .row>label{flex:1 1 9rem}
.ro{color:var(--muted);font-size:12px}
svg.spark{vertical-align:middle}
.sub{color:var(--muted);font-size:11.5px;margin-top:1px}
.sub.low{color:var(--weak);font-weight:600}
tr.grp td{background:var(--surface-2);font-weight:600;cursor:pointer}
tr.grp .roll{font-weight:400;color:var(--muted);margin-left:10px}
tr[data-dev]{cursor:pointer}
/* the same dialog as a device's on Devices and Rooms (_HISTORY_CSS #hv) */
dialog#dv{border-radius:12px;padding:0;width:min(52rem,calc(100vw - 32px));max-height:calc(100vh - 48px)}
#dv .hd{display:flex;gap:8px;align-items:flex-start;padding:14px 16px 10px;border-bottom:1px solid var(--line);
 position:sticky;top:0;background:var(--surface);z-index:1}
#dv .hd b{font-size:1.05rem}
#dv .x{background:none;border:0;color:var(--muted);font-size:20px;line-height:1;cursor:pointer;padding:2px 6px}
#dv .x:hover{color:var(--text)}#dv .x:focus-visible{outline:2px solid var(--accent);border-radius:6px}
#dv .bd{padding:12px 16px 16px}
/* the log-a-change and edit-details forms open in the same kind of dialog */
dialog#fdlg{border-radius:12px;padding:0;width:min(40rem,calc(100vw - 32px))}
#fdlg .hd{display:flex;gap:8px;align-items:center;padding:14px 16px 10px;border-bottom:1px solid var(--line)}
#fdlg .hd b{flex:1;font-size:1.05rem}
#fdlg .x{background:none;border:0;color:var(--muted);font-size:20px;line-height:1;cursor:pointer;padding:2px 6px}
#fdlg .x:hover{color:var(--text)}
#fdlg .bd{padding:12px 16px 16px}
#fdlg #form,#fdlg .dform{border:0;margin:0;padding:0;max-width:none;background:none}
.new{background:color-mix(in srgb,var(--accent) 18%,transparent);color:var(--accent);border-radius:8px;padding:0 6px;font-size:11px;font-weight:600;margin-left:6px}
.cta{color:var(--accent-soft);cursor:pointer;text-decoration:underline dotted}
#dv dl{display:grid;grid-template-columns:max-content 1fr;gap:2px 12px;margin:.6rem 0}
#dv dt{color:var(--muted)}#dv dd{margin:0}
#dv svg.chart{width:100%;height:130px;display:block}
#dv h3{font-size:.9rem;margin:.9rem 0 .3rem}
@media (max-width:600px){body{margin:.6rem}th,td{padding:4px 5px}}
__THEME__</style>
<h1>Batteries</h1><div id=sum>loading…</div>
<div class=bar>
 <input id=q type=search placeholder="Search batteries…" aria-label="Search batteries" style="width:16rem">
 <label>Group <select id=gb><option value="">(none)</option><option value=room>Room</option>
  <option value=type>Type</option><option value=app_label>App</option></select></label>
 <span class=spacer></span>
 <button class="btn pri" id=newb>+ Log battery change</button>
</div>
<dialog id=fdlg><div class=hd><b id=fdt></b><button class=x id=fdx type=button aria-label=Close title=Close>&times;</button></div><div class=bd>
<form id=form>
 <div class=row>
  <label>Device<input id=f_dev list=devs required maxlength=80></label>
  <label>What happened<select id=f_ev></select></label>
  <label>Date<input id=f_date type=date required></label>
 </div>
 <div class=row>
  <label>Battery<input id=f_bat placeholder="e.g. 2x CR123A" maxlength=60></label>
  <label>Level %<input id=f_lvl type=number min=0 max=100 placeholder="optional"></label>
 </div>
 <div class=row><label style="flex:1 1 100%">Notes<textarea id=f_note rows=2 maxlength=500></textarea></label></div>
 <button class="btn pri" type=submit id=f_save>Save</button>
 <button class=btn type=button id=f_cancel>Cancel</button>
 <input type=hidden id=f_id>
</form>
<form id=dform style="display:none" class=dform>
 <div class=row><span id=d_title class=ro style="flex:1 1 100%"></span></div>
 <div class=row>
  <label>Name<input id=d_name maxlength=60 placeholder="e.g. Office Humidor Thermometer"></label>
  <label>Room<select id=d_room></select></label>
  <label>Type<select id=d_type></select></label>
 </div>
 <div class=row><label style="flex-direction:row;align-items:center;gap:6px">
  <input type=checkbox id=d_track> <span id=d_trk>Track its battery (alert at 20%)</span></label></div>
 <button class="btn pri" type=submit>Save details</button>
 <button class=btn type=button id=d_cancel>Cancel</button>
 <input type=hidden id=d_dev>
</form>
</div></dialog>
<datalist id=devs></datalist>
<div class=wrap><table><thead><tr><th>Device</th><th>Room</th><th>Type</th><th>App</th><th>Level</th>
 <th>Trend</th><th>Battery</th><th>Last changed</th><th>Days</th><th>Every</th><th>Next due</th><th></th></tr></thead>
 <tbody id=t></tbody></table></div>
<h2>Change log</h2>
<div class=wrap><table><thead><tr><th>Date</th><th>Device</th><th>Event</th><th>Battery</th><th>Level</th>
 <th>Notes</th><th>Source</th><th></th></tr></thead><tbody id=lg></tbody></table></div>
<p class=ro id=ro hidden>Read-only: start the server with --allow-write to log changes here, or use: netinv battery log &quot;&lt;device&gt;&quot;</p>
<dialog id=dv><div id=dvb></div></dialog>
<script>
const WRITABLE=__WRITABLE__;
let B={devices:[],log:[],events:[]};
const today=()=>new Date(Date.now()-new Date().getTimezoneOffset()*6e4).toISOString().slice(0,10);
function color(p,lim){return p==null?'var(--faint)':p<=(lim||20)?'var(--weak)':p<=50?'var(--fair)':'var(--good)'}
const isLow=batteryLow;
const cap=w=>w?w[0].toUpperCase()+w.slice(1):'';
// '09:20' today, else the date
const when=t=>seenAt(t);
// A battery can read OK while the device is offline (a Blink camera), so say both.
function offline(s){return s.online===false?`<div class="sub low" title="did not answer the last check">offline`+
 (s.offline_since?' since '+esc(when(s.offline_since)):'')+'</div>':''}
function lvl(s){if(s.pct==null)return '<span class=ro>no reading yet</span>'+offline(s);
 // offline for hours while its app still says 'ok': the battery has likely run out
 if(s.possibly_dead)return `<span class=low style="color:var(--weak)" title="${esc(s.app_label||'Its app')} last said `+
  `${esc(s.label)}, but it has stopped answering: its battery has likely run out">Possibly dead battery</span>`+offline(s);
 // Blink and Flume give a word, not a number: show the word, not a made-up 100%.
 if(s.coarse)return `<span class="${isLow(s)?'low':''}" style="color:${color(s.pct,s.threshold)}" `+
  `title="${esc(s.app_label||'This app')} reports only ${esc(s.label)}, not a percentage">${esc(cap(s.label))}</span>`+offline(s);
 const lab=s.label&&isNaN(+s.label)&&s.label!=String(s.pct)?` <span class=ro>${esc(s.label)}</span>`:'';
 return `<span class=lvl><i style="width:${s.pct}%;background:${color(s.pct,s.threshold)}"></i></span>`+
  `<span class="${isLow(s)?'low':''}">${s.pct}%</span>${lab}`+offline(s)}
function spark(tr){if(!tr||tr.length<2)return '';const w=80,h=18;
 const pts=tr.map((p,i)=>`${(i/(tr.length-1)*w).toFixed(1)},${(h-p.pct/100*h).toFixed(1)}`).join(' ');
 return `<svg class=spark width=${w} height=${h} aria-label="level trend"><polyline fill=none stroke="${color(tr[tr.length-1].pct)}" stroke-width=1.5 points="${pts}"/></svg>`}
// The level trend's forecast (when it reaches its low %) beats the average gap between changes.
function due(s){const f=s.forecast;
 if(s.possibly_dead)return '<span class=due title="offline with a likely flat battery">now</span>';
 if(f)return `<span class="${f.days<=7?'due':''}" title="falling about ${f.per_month} points a month; reaches ${f.at}% around ${esc(f.date)}">~${esc(dayAt(f.date))}</span>`;
 if(!s.next_due)return '<span class=ro>-</span>';const late=s.next_due<=today();
 return `<span class="${late?'due':''}" title="${esc(s.next_due)}">${esc(dayAt(s.next_due))}</span>`}
function pass(txt){const q=document.getElementById('q').value.toLowerCase();return !q||txt.toLowerCase().includes(q)}
const GLBL={room:'(no room)',type:'(no type)',app_label:'(no app)'};
const collapsed={};
function store(k,v){try{localStorage.setItem(k,v)}catch(e){}}
try{gb.value=localStorage.getItem('netinvBattGroup')||''}catch(e){}
// friendly name, then what it is: 'Smart Life DY QSLOCK · Garage door' (the monitor's own name)
function devCell(s){const sub=[s.model,s.name!=s.device?s.device:''].filter(Boolean).join(' · ');
 const raw=!s.room&&(s.name||s.device)==s.device&&/^H\\d{4}_|_[0-9A-F]{4}$/.test(s.device);
 return `<b>${esc(s.name||s.device)}</b>`+(s.new?`<span class=new title="tracked automatically ${esc(seenAt(s.new))}">new</span>`:'')+
  (raw&&WRITABLE?` <span class=cta data-details="${esc(s.device)}">name it</span>`:'')+
  (WRITABLE?` <span class=edit title="edit name, room, type" data-details="${esc(s.device)}">&#9998;</span>`:'')+
  (sub?`<div class=sub>${esc(sub)}</div>`:'')}
function opt(v,cur,label){return `<option value="${esc(v)}"${v==cur?' selected':''}>${esc(label||v)}</option>`}
function openDetails(dev){const s=B.devices.find(x=>x.device==dev);if(!s)return;
 form.style.display='none';dform.style.display='block';d_dev.value=dev;
 d_title.textContent=(s.name||dev)+(s.name!=dev?' ('+dev+')':'');
 d_name.value=s.name||dev;
 d_room.innerHTML=opt('',s.room,'(none)')+(B.rooms||[]).map(r=>opt(r,s.room)).join('');
 d_type.innerHTML=opt('',s.type,'(none)')+(B.types||[]).map(t=>opt(t,s.type)).join('');
 d_track.checked=!!s.tracked;d_trk.textContent=`Track its battery (alert at ${s.threshold||20}%)`;
 fdt.textContent='Edit details';if(!fdlg.open)fdlg.showModal();d_name.focus()}
// One device's history: the change log and every level reading. A live server
// answers api/battery?device= with the full history; a static snapshot can't,
// so it falls back to the list's own data (the last 60 readings).
let dvDev=null;
function chart(hist,log){if(hist.length<1)return '<p class=ro>No level readings yet.</p>';
 const W=600,H=120,L=30,R=6,T=6,Bm=18,ts=hist.map(h=>Date.parse(h.t)),
  t0=Math.min(...ts),t1=Math.max(...ts,t0+36e5),x=t=>L+(t-t0)/(t1-t0)*(W-L-R),y=p=>T+(1-p/100)*(H-T-Bm);
 let g='';for(const p of [0,20,50,100])g+=`<line x1=${L} x2=${W-R} y1=${y(p)} y2=${y(p)} stroke="#223148"/>`+
  `<text x=${L-4} y=${y(p)+3} font-size=9 fill="#94a3b8" text-anchor=end>${p}</text>`;
 for(const e of log){const t=Date.parse(e.Date);if(isNaN(t)||t<t0||t>t1)continue;
  g+=`<line x1=${x(t)} x2=${x(t)} y1=${T} y2=${H-Bm} stroke="#2dd4bf" stroke-dasharray="3 3"><title>${esc(e.Date+' '+e.Event)}</title></line>`}
 const pts=hist.map((h,i)=>`${x(ts[i]).toFixed(1)},${y(h.pct).toFixed(1)}`).join(' ');
 g+=`<polyline fill=none stroke="${color(hist[hist.length-1].pct)}" stroke-width=1.8 points="${pts}"/>`;
 if(hist.length==1)g+=`<circle cx=${x(ts[0])} cy=${y(hist[0].pct)} r=3 fill="${color(hist[0].pct)}"/>`;
 const d=t=>new Date(t).toISOString().slice(0,10);
 g+=`<text x=${L} y=${H-4} font-size=9 fill="#94a3b8">${d(t0)}</text><text x=${W-R} y=${H-4} font-size=9 fill="#94a3b8" text-anchor=end>${d(t1)}</text>`;
 return `<svg class=chart viewBox="0 0 ${W} ${H}" preserveAspectRatio=none role=img aria-label="battery level over time">${g}</svg>`}
function logRows(log){return log.length?`<div class=wrap><table><thead><tr><th>Date</th><th>Event</th><th>Battery</th><th>Level</th><th>Notes</th><th></th></tr></thead><tbody>`+
 log.map(e=>`<tr class="${e.Source=='auto'?'auto':''}"><td title="${esc(e.Date)}">${esc(dayAt(e.Date))}</td><td><span class=pill>${esc(e.Event)}</span>${e.Source=='auto'?' <span class=ro>detected</span>':''}</td>`+
  `<td>${esc(e.Battery)}</td><td>${e.Level?esc(e.Level)+'%':''}</td><td class=notes>${esc(e.Notes)}</td><td>`+
  (WRITABLE?`<span class=edit title=edit data-edit="${esc(e.Id)}">&#9998;</span><span class=edit title=delete data-del="${esc(e.Id)}">&#10005;</span>`:'')+
  `</td></tr>`).join('')+'</tbody></table></div>':'<p class=ro>No battery changes logged yet.</p>'}
function readRows(hist){if(!hist.length)return '';const r=[...hist].reverse();
 return `<details><summary>${hist.length} level reading${hist.length!=1?'s':''}</summary><div class=wrap style="max-height:14rem;overflow:auto"><table><thead><tr><th>Time</th><th>Level</th><th>Reported</th><th>By</th></tr></thead><tbody>`+
  r.map(h=>`<tr><td>${esc((h.t||'').replace('T',' ').slice(0,16))}</td><td>${h.pct}%</td><td>${h.label&&h.label!=String(h.pct)?esc(h.label):''}</td><td>${esc(h.by||'')}</td></tr>`).join('')+'</tbody></table></div></details>'}
// Each battery's life, newest first: shrinking days or a faster drain from
// one to the next is a pack wearing out.
function cycleRows(c){if(c.length<1)return'';
 return `<h3>Each battery</h3><div class=wrap><table><thead><tr><th>Fitted</th><th>Until</th><th>Lasted</th><th>Drain</th><th>Battery</th></tr></thead><tbody>`+
  c.slice().reverse().map(x=>`<tr><td>${esc(dayAt(x.from))} <span class=ro>${esc(x.event)}</span></td><td>${x.ongoing?'<span class=ro>in use</span>':esc(dayAt(x.to))}</td>`+
   `<td>${x.days} day${x.days!=1?'s':''}${x.ongoing?' so far':''}</td><td>${x.per_month!=null?'~'+x.per_month+' pts/month':'<span class=ro>-</span>'}</td><td>${esc(x.battery)}</td></tr>`).join('')+
  `</tbody></table></div>`}
async function openDevice(dev){const s=B.devices.find(x=>x.device==dev);if(!s)return;dvDev=dev;
 let log=B.log.filter(e=>e.Device==dev),hist=(s.trend||[]).map(p=>({t:p.t,pct:p.pct})),full=false;
 const draw=()=>{if(dvDev!=dev)return;const kv=(k,v)=>v||v===0?`<dt>${k}</dt><dd>${esc(v)}</dd>`:'';
  const sub=[s.model,s.name!=s.device?s.device:''].filter(Boolean).join(' · ');
  dvb.innerHTML=`<div class=hd><div style=flex:1;min-width:0><b>${esc(s.name||s.device)}</b>${sub?`<div class=sub>${esc(sub)}</div>`:''}</div>`+
   (WRITABLE?`<button class=btn data-details="${esc(dev)}">Edit details</button><button class="btn pri" data-log="${esc(dev)}">Log change</button>`:'')+
   `<button class=x id=dvx aria-label=Close title=Close>&times;</button></div><div class=bd>`+
   `<div>${lvl(s)}</div><dl>`+kv('Room',s.room)+kv('Type',s.type)+kv('App',s.app_label)+
   kv('Battery',s.battery)+kv('Last changed',dayAt(s.last_changed))+kv('Days since',s.days_since)+
   kv('Lasts about',s.avg_days?s.avg_days+' days':'')+kv('Next due',dayAt(s.next_due))+(s.forecast?kv('Forecast',`reaches ${s.forecast.at}% around ${dayAt(s.forecast.date)} (falling ~${s.forecast.per_month} points a month)`):'')+
   kv('Alerts at',s.tracked?(s.threshold||20)+'%':'not tracked')+kv('Reported by',s.provider)+`</dl>`+
   cycleRows(s.cycles||[])+
   `<h3>Level over time</h3>`+chart(hist,log)+(full||hist.length<2?'':'<p class=ro>Showing the latest readings.</p>')+readRows(hist)+
   `<h3>Battery changes (${log.length})</h3>`+logRows(log)+`</div>`;
  dvx.onclick=()=>dv.close()};
 draw();if(!dv.open)dv.showModal();
 try{const j=await getJSON('api/battery?device='+encodeURIComponent(dev));
  log=j.log||log;hist=(j.history||[]).map(h=>({t:h.Time,pct:+h.Pct,label:h.Level,by:h.Provider}));full=true;draw()}catch(e){}}
dv.addEventListener('close',()=>{dvDev=null});
function rowHtml(s){
 const room=s.room?esc(s.room):WRITABLE?`<span class=cta data-details="${esc(s.device)}">set room</span>`:'<span class=ro>-</span>';
 return `<tr data-dev="${esc(s.device)}"><td>${devCell(s)}</td><td>${room}</td>`+
  `<td>${esc(s.type)||'<span class=ro>-</span>'}</td><td>${esc(s.app_label)||'<span class=ro>-</span>'}</td>`+
  `<td>${lvl(s)}</td><td>${spark(s.trend)}</td>`+
  `<td>${esc(s.battery)||'<span class=ro>-</span>'}</td><td title="${esc(s.last_changed)}">${esc(dayAt(s.last_changed))||'<span class=ro>-</span>'}</td>`+
  `<td>${s.days_since??'-'}</td><td>${s.avg_days?s.avg_days+'d':'-'}</td><td>${due(s)}</td>`+
  `<td>${WRITABLE?`<button class=btn data-log="${esc(s.device)}">Log change</button>`:''}</td></tr>`}
function render(){
 const lowN=B.devices.filter(isLow).length,offN=B.devices.filter(s=>s.online===false).length,
  newN=B.devices.filter(s=>s.new).length;
 sum.innerHTML=`<b>${B.devices.length}</b> battery devices · <span class=${lowN?'low':''}>${lowN} low</span>`+
  (offN?` · <span class=low>${offN} offline</span>`:'')+(newN?` · ${newN} new this week`:'')+` · ${B.log.length} logged changes`;
 const rows=B.devices.filter(s=>pass([s.device,s.name,s.room,s.type,s.app_label,s.model,s.battery].join(' ')));
 const g=gb.value;let html='';
 if(!g)html=rows.map(rowHtml).join('');
 else{const groups={};rows.forEach(s=>{const k=s[g]||GLBL[g];(groups[k]=groups[k]||[]).push(s)});
  const keys=Object.keys(groups).sort((a,b)=>(a.startsWith('(')-b.startsWith('('))||a.localeCompare(b));
  for(const k of keys){const items=groups[k],low=items.filter(isLow).length,id=g+':'+k;
   html+=`<tr class=grp data-grp="${esc(id)}"><td colspan=12>${collapsed[id]?'▸':'▾'} ${esc(k)}`+
    `<span class=roll>${items.length} device${items.length!=1?'s':''}${low?` · <span class=low>${low} low</span>`:''}</span></td></tr>`;
   if(!collapsed[id])html+=items.map(rowHtml).join('')}}
 t.innerHTML=html||'<tr><td colspan=12 class=ro style=padding:12px>'+(B.devices.length?'No batteries match.':
  'No battery devices yet: add monitors with a battery threshold (netinv monitor suggest).')+'</td></tr>';
 const byId=Object.fromEntries(B.devices.map(s=>[s.device,s]));
 const lname=e=>{const s=byId[e.Device];return s&&s.name&&s.name!=e.Device?
  `${esc(s.name)}<div class=sub>${esc(e.Device)}</div>`:esc(e.Device)};
 const lrows=B.log.filter(e=>pass([e.Device,(byId[e.Device]||{}).name,e.Notes,e.Battery].join(' ')));
 lg.innerHTML=lrows.map(e=>`<tr class="${e.Source=='auto'?'auto':''}"><td title="${esc(e.Date)}">${esc(dayAt(e.Date))}</td><td>${lname(e)}</td>`+
  `<td><span class=pill>${esc(e.Event)}</span></td><td>${esc(e.Battery)}</td><td>${e.Level?esc(e.Level)+'%':''}</td>`+
  `<td class=notes>${esc(e.Notes)}</td><td>${esc(e.Source)}</td><td>`+
  (WRITABLE?`<span class=edit title=edit data-edit="${esc(e.Id)}">&#9998;</span><span class=edit title=delete data-del="${esc(e.Id)}">&#10005;</span>`:'')+
  `</td></tr>`).join('')||'<tr><td colspan=8 class=ro style=padding:12px>Nothing logged yet.</td></tr>';
 devs.innerHTML=[...new Set([...B.devices.map(s=>s.device),...B.log.map(e=>e.Device)])].sort()
  .map(d=>`<option value="${esc(d)}">`).join('');
 f_ev.innerHTML=B.events.map(v=>`<option>${esc(v)}</option>`).join('');
 ro.hidden=WRITABLE;   // the note is HTML (it may hold a sign-in link), never a JS string
 newb.style.display=WRITABLE?'':'none'}
function openForm(dev,e){form.style.display='block';dform.style.display='none';f_id.value=e?e.Id:'';
 f_dev.value=e?e.Device:(dev||'');f_ev.value=e?e.Event:'replaced';f_date.value=e?e.Date:today();
 const s=B.devices.find(x=>x.device==f_dev.value);
 f_bat.value=e?e.Battery:(s&&s.battery)||'';f_lvl.value=e?e.Level:'';f_note.value=e?e.Notes:'';
 f_save.textContent=e?'Save changes':'Save';
 fdt.textContent=e?'Edit battery change':'Log a battery change';if(!fdlg.open)fdlg.showModal();f_dev.focus()}
form.addEventListener('submit',async ev=>{ev.preventDefault();
 const body={device:f_dev.value,event:f_ev.value,date:f_date.value,battery:f_bat.value,level:f_lvl.value,notes:f_note.value};
 try{if(f_id.value)await postJSON('/api/battery-edit',{id:f_id.value,...body});else await postJSON('/api/battery-log',body);
  form.style.display='none';fdlg.close();say((f_id.value?'Updated ':'Logged ')+body.event+' for '+body.device+'.');await load()}
 catch(e){say('Not saved: '+e.message,true)}});
f_cancel.onclick=()=>fdlg.close();
fdx.onclick=()=>fdlg.close();
fdlg.addEventListener('close',()=>{form.style.display='none';dform.style.display='none'});
fdlg.addEventListener('click',ev=>{if(ev.target===fdlg)fdlg.close()});
dform.addEventListener('submit',async ev=>{ev.preventDefault();
 const body={device:d_dev.value,name:d_name.value,room:d_room.value,type:d_type.value,tracked:d_track.checked};
 try{const j=await postJSON('/api/battery-device',body);fdlg.close();
  say((j.details&&j.details.linked?'Linked '+body.device+' to '+body.name:'Saved details for '+(body.name||body.device))+
   (body.tracked?'':' (battery no longer tracked)')+'.');await load()}
 catch(e){say('Not saved: '+e.message,true)}});
d_cancel.onclick=()=>fdlg.close();
newb.onclick=()=>openForm('');
document.addEventListener('click',async ev=>{const el=ev.target;
 const grp=el.closest&&el.closest('tr.grp');
 if(grp){collapsed[grp.dataset.grp]=!collapsed[grp.dataset.grp];render();return}
 const inDv=dv.contains(el),acts=['details','log','edit','del'].some(k=>el.dataset[k]!=null);
 if(inDv&&acts&&el.dataset.del==null)dv.close();
 if(el.dataset.details!=null){openDetails(el.dataset.details);return}
 if(el.dataset.log!=null)openForm(el.dataset.log);
 else if(el.dataset.edit)openForm('',B.log.find(e=>e.Id==el.dataset.edit));
 else if(el.dataset.del){const e=B.log.find(x=>x.Id==el.dataset.del);
  if(!e||!confirm(`Delete the ${e.Event} entry for ${e.Device} on ${e.Date}?`))return;
  try{await postJSON('/api/battery-delete',{id:e.Id});say('Deleted.');await load();if(dvDev)openDevice(dvDev)}catch(x){say('Not deleted: '+x.message,true)}}
 else if(!inDv&&!acts&&el.tagName!='BUTTON'){const row=el.closest&&el.closest('tr[data-dev]');if(row)openDevice(row.dataset.dev)}});
dv.addEventListener('click',ev=>{if(ev.target===dv)dv.close()});
q.addEventListener('input',render);
gb.addEventListener('change',()=>{store('netinvBattGroup',gb.value);render()});
const load=live(async last=>{const got=await getJSON('api/batteries');if(last()){B=got;if(form.style.display!='block')render()}});
load();poll(load,60000)</script>"""


# Traffic (traffic.py): the last sample of the network. Same look as _BATTERY_PAGE.
_TRAFFIC_PAGE = """<!doctype html><meta charset=utf-8><title>netinventory traffic</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
:root{--head:var(--surface-2);--high:var(--weak);--medium:var(--fair);--low:#60a5fa;--info:var(--muted)}
*{box-sizing:border-box}
body{font:13px system-ui;margin:1rem;color:var(--text)}
h1{font-size:1.2rem;margin:.2rem 0}h2{font-size:1rem;margin:1.3rem 0 .4rem}
#sum{color:var(--muted);margin:.2rem 0 .6rem}
.bar{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:.5rem}
.spacer{flex:1}
.btn{border:1px solid var(--line);border-radius:6px;padding:4px 9px;background:var(--surface);cursor:pointer;color:inherit;text-decoration:none;font:13px system-ui}
.btn.pri{background:var(--head);color:var(--text);border-color:var(--head)}
.btn:disabled{opacity:.5;cursor:default}
.wrap{overflow-x:auto;border:1px solid var(--line);border-radius:6px}
table{border-collapse:collapse;width:100%}
th,td{padding:4px 8px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap;vertical-align:top}
td.wrapc{white-space:normal;min-width:14rem}
thead th{background:var(--head);color:var(--text);position:sticky;top:0}
tbody tr:hover{background:var(--hover)}
.num{text-align:right;font-variant-numeric:tabular-nums}
.sub{color:var(--muted);font-size:11.5px;margin-top:1px}
.sev{display:inline-block;border-radius:8px;padding:1px 7px;font-size:11.5px;font-weight:600;color:var(--text)}
.sev.high{background:var(--high)}.sev.medium{background:var(--medium)}
.sev.low{background:var(--low)}.sev.info{background:var(--info)}
.issue{border:1px solid var(--line);border-left:4px solid var(--info);border-radius:6px;padding:8px 12px;margin:0 0 8px;background:var(--surface)}
.issue.high{border-left-color:var(--high)}.issue.medium{border-left-color:var(--medium)}.issue.low{border-left-color:var(--low)}
.issue h3{font-size:.95rem;margin:0 0 4px;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.issue p{margin:4px 0;line-height:1.4}
.issue .fix{color:var(--accent-soft)}
.issue:target{box-shadow:0 0 0 2px var(--accent)}
.dev{display:inline-block;background:var(--surface-2);border-radius:8px;padding:1px 7px;margin:2px 4px 2px 0;font-size:12px}
.meter{display:inline-block;height:9px;background:var(--head);border-radius:4px;vertical-align:middle;opacity:.8;min-width:2px}
.ro{color:var(--muted);font-size:12px}
.empty{border:1px dashed var(--line);border-radius:8px;padding:14px;color:var(--muted);background:var(--surface)}
.cols{display:grid;grid-template-columns:repeat(auto-fit,minmax(26rem,1fr));gap:0 18px}.cols>div{min-width:0}
code{background:var(--surface-2);border-radius:4px;padding:0 4px}
.where{background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:8px 12px;margin:0 0 .7rem}
.where .row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.where b{color:var(--text)}.where .mut{color:var(--muted)}.where .why{color:var(--fair)}
.where select{padding:3px 6px;font:13px system-ui;border:1px solid var(--line);border-radius:6px;background:var(--surface);color:inherit;max-width:100%}
details.help{margin-top:6px}details.help summary{cursor:pointer;color:var(--accent);font-size:12.5px}
details.help ul{margin:6px 0;padding-left:18px;color:var(--muted);font-size:12.5px}details.help li{margin:3px 0}
@media (max-width:600px){body{margin:.6rem}th,td{padding:4px 5px}.cols{grid-template-columns:1fr}}
__THEME__</style>
<h1>Traffic</h1><div id=sum>loading…</div>
<div class=where id=where></div>
<div class=bar>
 <button class="btn pri" id=run style=display:none>Run now</button>
 <span id=state class=ro></span>
 <span class=spacer></span>
</div>
<div id=body></div>
<p class=ro>Broadcast and multicast reach every device, so those numbers cover the whole network.
Ordinary traffic between one device and the internet (streaming, cloud uploads) only passes
through the gateway, so the listening machine sees just its own; the gateway doesn't report the rest.</p>
<script>
const WRITABLE=__WRITABLE__;
const $=id=>document.getElementById(id);
const SEV={high:'High',medium:'Medium',low:'Low',info:'Info'};
const pill=s=>`<span class="sev ${esc(s)}">${SEV[s]||esc(s)}</span>`;
// Every count from traffic.json goes through num(): the file is synced between
// machines, so a field is a number only once it has been made one here.
const num=v=>{const x=Number(v);return Number.isFinite(x)?x:0};
const kb=v=>{const n=num(v);return n>=1048576?(n/1048576).toFixed(1)+' MB':n>=1024?(n/1024).toFixed(1)+' KB':n+' B'};
const nm=d=>d.name||d.mac+(d.private?' (private MAC)':'');
const devcell=d=>`<b>${esc(nm(d))}</b>`+(d.name?`<div class=sub>${esc(d.mac)}</div>`:'');
const when=s=>esc(String(s||'').replace('T',' ').slice(0,16));
let T=null,pending=0,timer=null,wasRunning=false;
function table(head,rows){return `<div class=wrap><table><thead><tr>${head.map(h=>
 `<th${h[1]?' class=num':''}>${esc(h[0])}</th>`).join('')}</tr></thead><tbody>${rows.join('')||
 `<tr><td colspan=${head.length} class=ro>none</td></tr>`}</tbody></table></div>`}
const SHORT={scanner:'the Mac',hub:'the Pi',web:'the website'};
function whereBox(t){
 const W=t.places||[],w=W.find(x=>x.node==t.runs_on)||{};
 const machine=w.host?` (${esc(w.host)}${w.ip?' · '+esc(w.ip):''})`:'';
 let h=`<div class=row><span>Captured by <b>${esc(SHORT[t.runs_on]||t.runs_on)}</b>${machine}</span>`;
 if(WRITABLE)h+=`<label class=mut for=wsel>change:</label><select id=wsel aria-label="Which copy captures traffic">`+
  W.map(x=>`<option value="${x.node}"${x.node==t.runs_on?' selected':''}${!x.can&&x.node!=t.runs_on?' disabled':''}>`+
   esc(SHORT[x.node].replace(/^the /,''))+(x.host?' · '+esc(x.host):'')+(x.can?'':' · '+esc(x.why))+'</option>').join('')+'</select>';
 h+='</div><div class=mut>'+[w.capture?esc(w.capture):'',w.every?'a sample every '+esc(w.every):'',
  t.state=='off'?'<span class=why>turned off on the Sources page</span>':t.state=='paused'?'<span class=why>paused on the Sources page</span>':'',
  !w.can&&w.why?`<span class=why>${esc(SHORT[t.runs_on])} can't capture: ${esc(w.why)}</span>`:'',
  t.by&&t.by.label?`last sample by ${esc(t.by.label)}${t.by.host?' ('+esc(t.by.host)+')':''}`:''].filter(Boolean).join(' · ')+'</div>';
 h+=`<details class=help><summary>What is this, and which should I pick?</summary><ul>
<li>A <b>traffic sample</b> listens to the home network for a few minutes and looks for devices flooding it, misconfigured ones and broadcast storms. It needs a machine at home that can watch the wire.</li>
<li><b>The Mac</b> starts each capture on the Pi over ssh and analyses it on the Mac. It only runs while the Mac is on, awake and at home.</li>
<li><b>The Pi</b> captures and analyses by itself (with sudo), so samples keep coming when the Mac is asleep or away. Pick it unless the Mac sees traffic the Pi doesn't.</li>
<li><b>The website</b> can't: it isn't on the home network.</li>
<li><b>Run now</b> on a copy that doesn't capture asks the one that does; it starts within a minute or two and this page updates.</li>
<li>The same choice is under Traffic on the Sources page, where it can also be paused.</li></ul></details>`;
 $('where').innerHTML=h}
document.addEventListener('change',async e=>{if(e.target.id!='wsel')return;
 const v=e.target.value,w=(T.places||[]).find(x=>x.node==v)||{};
 if(!confirm(`Have ${SHORT[v]} take the traffic samples from now on?`+(w.capture?` It ${w.capture}.`:'')+(w.heard?'':` (${SHORT[v]} hasn't reported yet; it starts once it runs this version.)`))){render();return}
 if(await attempt('Not changed','/api/source-set',{source:'traffic',runs_on:v}))say(`${SHORT[v]} takes the samples now.`);
 load()});
function render(){
 const t=T||{};
 whereBox(t);
 $('run').style.display=WRITABLE&&t.can_run?'':'none';
 const running=t.running||Date.now()<pending;
 $('run').disabled=!!running;
 if(running){const r=t.running||{};
  $('state').textContent=`Listening${r.via?' on '+r.via:''}${r.seconds?' for '+r.seconds+' s':''}`+
   `${r.started?' since '+String(r.started).slice(11,16):''}… the page updates when it's done.`}
 else $('state').textContent=t.every?`A new sample every ${t.every}.`:'';
 if(wasRunning&&!running){const lr=t.last_run||{};
  if(lr.error)say('The run failed: '+lr.error,true);else say('Updated.')}
 wasRunning=!!running;
 if(!t.captured_at){$('sum').textContent='No sample yet.';
  $('body').innerHTML=`<div class=empty>Nothing has been captured yet. ${t.can_run&&WRITABLE?'Press <b>Run now</b> for a first sample.':''}
  Pick the copy that captures above (the Pi needs <code>traffic_via = sudo</code>, the Mac
  <code>traffic_via = user@pi</code>, in its config); it then takes a sample on its own every hour or so.</div>`;return}
 const tt=t.totals||{},g=num((tt.broadcast||{}).kbps)+num((tt.multicast||{}).kbps);
 $('sum').innerHTML=`Listened ${Math.round(num(t.seconds))} s on ${esc(t.where)} at ${when(t.captured_at)}
  · ${num(t.frames).toLocaleString()} packets · broadcast + multicast ${g.toFixed(1)} kbit/s`;
 const bad=(t.devices||[]).filter(d=>d.worst!='info'),info=(t.devices||[]).filter(d=>d.worst=='info');
 let h='';
 h+=`<h2>Devices to look at (${bad.length})</h2>`;
 h+=bad.length?table([['Device'],['IP'],['Worst'],['Problems'],['Broadcasts/min',1]],bad.map(d=>
  `<tr><td>${devcell(d)}</td><td>${esc(d.ip)}</td><td>${pill(d.worst)}</td><td class=wrapc>${
  d.issues.map(i=>`<a href="#i-${esc(i.kind)}">${esc(i.title)}</a>`).join('<br>')}</td><td class=num>${num(d.per_min)}</td></tr>`))
  :'<div class=empty>No device is misbehaving in this sample.</div>';
 if(info.length)h+=`<p class=ro>Also noted (no action needed): ${info.map(d=>esc(nm(d))).join(', ')}.</p>`;
 h+=`<h2>Issues (${(t.issues||[]).length})</h2>`;
 const seen={};
 h+=(t.issues||[]).map(i=>{const id=seen[i.kind]?'':` id="i-${esc(i.kind)}"`;seen[i.kind]=1;
  return `<div class="issue ${esc(i.severity)}"${id}><h3>${pill(i.severity)} ${esc(i.title)}</h3>
  ${i.devices.length?`<div>${i.devices.map(d=>`<span class=dev title="${esc(d.mac)}">${esc(nm(d))}</span>`).join('')}</div>`:''}
  <p>${esc(i.detail)}</p>${i.fix?`<p class=fix><b>Fix:</b> ${esc(i.fix)}</p>`:''}</div>`}).join('')
  ||'<div class=empty>None found in this sample.</div>';
 const gs=t.group_services||[],mx=Math.max(...gs.map(r=>num(r.kbps)),.001);
 h+=`<div class=cols><div><h2>Broadcast &amp; multicast by service</h2>`+table(
  [['Service'],['kbit/s',1],[''],['Data',1],['Packets',1],['Devices',1]],gs.map(r=>
  `<tr><td>${esc(r.service)}</td><td class=num>${num(r.kbps).toFixed(1)}</td><td><span class=meter style="width:${
  Math.round(80*num(r.kbps)/mx)}px"></span></td><td class=num>${kb(r.bytes)}</td><td class=num>${num(r.packets)}</td><td class=num>${num(r.devices)}</td></tr>`));
 h+=`</div><div><h2>This machine's own traffic${t.iface?' ('+esc(t.iface)+')':''}</h2>`+table(
  [['Service'],['kbit/s',1],['Data',1],['Packets',1],['Peers',1]],(t.mine||[]).map(r=>
  `<tr><td>${esc(r.service)}</td><td class=num>${num(r.kbps).toFixed(1)}</td><td class=num>${kb(r.bytes)}</td><td class=num>${num(r.packets)}</td><td class=num>${num(r.peers)}</td></tr>`));
 h+=`</div></div><h2>Top broadcasters</h2>`+table(
  [['Device'],['IP'],['Per min',1],['Broadcast',1],['Multicast',1],['Main services']],(t.senders||[]).map(s=>
  `<tr><td>${devcell(s)}</td><td>${esc(s.ip)}</td><td class=num>${num(s.per_min)}</td><td class=num>${num(s.broadcast)}</td><td class=num>${num(s.multicast)}</td><td class=wrapc>${
  s.services.map(x=>esc(x[0])+' '+num(x[1])).join(', ')}${s.via.length?`<div class=sub>heard via ${esc(s.via.join(', '))}</div>`:''}</td></tr>`));
 if((t.repeaters||[]).length)h+=`<p class=ro>${t.repeaters.map(r=>`${esc(nm(r))} repeated ${num(r.repeated)} packets for ${num((r.for||[]).length)} other devices`).join('; ')} (not counted above).</p>`;
 if(t.converted)h+=`<p class=ro>${num(t.converted)} broadcast/multicast packets arrived as unicast (the access point converts them per client); they're counted as group traffic.</p>`;
 if((t.duplicates||{}).frames)h+=`<p class=ro>${num(t.duplicates.frames)} duplicate copies of the same packets (${kb(t.duplicates.bytes)}) are left out of every count.</p>`;
 $('body').innerHTML=h;
 if(location.hash){const el=document.getElementById(location.hash.slice(1));if(el)el.scrollIntoView()}}
function schedule(){clearTimeout(timer);if((T&&T.running)||Date.now()<pending)timer=setTimeout(load,4000)}
const load=live(async last=>{const got=await getJSON('api/traffic');if(last()){T=got;render();schedule()}});
$('run').addEventListener('click',async()=>{
 $('run').disabled=true;
 const j=await attempt('Not started','/api/traffic-run',{});
 if(!j){$('run').disabled=false;return}
 if(j.queued){say(`Asked ${j.on}, which runs the capture: it starts at its next check (within a few minutes).`);$('run').disabled=false;return}
 pending=Date.now()+15000;say(`Listening for ${j.seconds} s…`);render();schedule()});
load();poll(load,60000)</script>"""


# The Help page's docs: id -> title and path from the engine folder. A copy
# that has only the engine (the website) shows the ones it has.
HELP_DOCS = (("readme", "Overview", os.path.join("..", "README.md")),
             ("engine", "Setup, commands and pages", "README.md"),
             ("app", "The phone app", os.path.join("..", "app", "README.md")))


def api_help(doc=None):
    """GET /api/help: [{id, title}] of the docs on this copy; with doc, its
    {id, title, markdown}, or None for an unknown or missing one. Only the
    listed files, never a path from the request."""
    have = [(i, t, os.path.join(HERE, p)) for i, t, p in HELP_DOCS
            if os.path.isfile(os.path.join(HERE, p))]
    if doc is None:
        return [{"id": i, "title": t} for i, t, _p in have]
    hit = next((x for x in have if x[0] == doc), None)
    if hit is None:
        return None
    with open(hit[2], encoding="utf-8") as f:
        return {"id": hit[0], "title": hit[1], "markdown": f.read()[:400000]}


API_PATHS = ("/api/devices", "/api/summary", "/api/alerts", "/api/events",
             "/api/monitors", "/api/batteries", "/api/board", "/api/traffic",
             "/api/pairs", "/api/health", "/api/people", "/api/status", "/api/sources",
             "/api/push")


def api_payload(path):
    """What GET <path> answers with, or None for an unknown path."""
    master = shown(load_master())
    enrich_vendors(master)
    if path == "/api/devices":
        return api_devices(master)
    if path == "/api/summary":
        return api_summary(master)
    if path == "/api/pairs":
        return api_pairs(master)
    if path == "/api/health":
        import health
        return health.summary(SOURCE_HEALTH, off=sources_off())
    if path == "/api/people":
        return api_people(master)
    if path == "/api/sources":
        return api_sources()
    if path == "/api/push":
        return api_push()
    if path == "/api/status":
        return api_status()
    if path == "/api/alerts":
        return evaluate_alerts(master)
    if path == "/api/events":
        return recent_events()
    if path == "/api/monitors":
        return api_monitors()
    if path == "/api/batteries":
        return api_batteries()
    if path == "/api/traffic":
        return api_traffic()
    if path == "/api/board":
        import home
        import status
        b = board_last_seen(
            home.board(list(master.values()), home.load_rooms(ROOMS_CSV),
                       home.load_home(HOME_CSV), home.load_types(TYPES_CSV),
                       home.load_apps(APPS_CSV)), master)
        # a list of its own: only the Tree page shows these
        b["sense"] = home.sense_loads(b, status.load_json(HA_PRESENCE).get("devices"))
        return b
    return None


# The pages' read-only hints say how to make them writable; a static copy
# never can be, so they say where the snapshot came from instead.
VIEW_ONLY_NOTE = "View only: changes need a sign-in in the netinventory editors group."


def view_only_note(who="", page_url=""):
    """The view-only line for a visitor who may not edit: who they are
    signed in as, if anyone, and, when the site has a sign-in
    (NETINV_SIGNIN_URL, '{rd}' standing for the page to come back to), a link
    to sign in again. A sign-in from before someone joined the editors group
    carries no groups, and without the link the page offered no way out."""
    import html as _h
    from urllib.parse import quote
    note = (f"View only: your sign-in ({_h.escape(who)}) doesn't show the netinventory "
            "editors group. If you were added recently, sign in again." if who else VIEW_ONLY_NOTE)
    if SIGNIN_URL:
        href = SIGNIN_URL.replace("{rd}", quote(page_url, safe=""))
        note += f' <a href="{_h.escape(href)}">{"Sign in again" if who else "Sign in"}</a>'
    return note
_RO_HINTS = ("Read-only: start with\n <code>netinv serve --allow-write</code> to move devices.",
             "Read-only: start with <code>netinv serve --allow-write</code> to assign devices.",
             "Read-only: start the server with --allow-write to log changes here, "
             "or use: netinv battery log &quot;&lt;device&gt;&quot;")


def export_site(out):
    """Write the three pages and every GET API answer as plain files under
    <out>, so a static web server can show a read-only copy. /rooms becomes
    rooms/index.html with <base href="../">, so its relative links and fetches
    (api/board, batteries) resolve from the site root as they do under serve;
    /api/board becomes a file named api/board."""
    import json as _json
    note = f"Read-only snapshot taken {now_stamp()}; changes are made at home."
    pages = {"index.html": (_DASHBOARD, "devices"), "rooms/index.html": (_ROOMS_PAGE, "rooms"),
             "tree/index.html": (_TREE_PAGE, "tree"),
             "batteries/index.html": (_BATTERY_PAGE, "batteries"),
             "traffic/index.html": (_TRAFFIC_PAGE, "traffic"),
             "people/index.html": (_PEOPLE_PAGE, "people"),
             "status/index.html": (_STATUS_PAGE, "status"),
             "sources/index.html": (_SOURCES_PAGE, "sources"),
             "help/index.html": (_HELP_PAGE, "help")}
    files = {}
    banner = (f'<div style="background:var(--warn-bg);color:var(--fair);padding:6px 12px;'
              f'border-bottom:1px solid var(--warn-line);margin:0 -16px">{note}</div>')
    for rel, (page, active) in pages.items():
        html = render_page(page, active, ro_note=note)
        # Every page says it's a snapshot (the dashboard has no read-only
        # hint to replace), and none polls for news that can't come.
        html = html.replace("</style>", "</style>" + banner, 1)
        html = re.sub(r"\bpoll\(load\w*,\d+\)", "0", html)
        if "/" in rel:
            html = html.replace("<meta charset=utf-8>", '<meta charset=utf-8><base href="../">', 1)
        files[rel] = html.encode()
    for p in API_PATHS:
        files[p.lstrip("/")] = _json.dumps(api_payload(p)).encode()
    for rel, body in files.items():
        dest = os.path.join(out, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(body)
    return sorted(files)


def cmd_export_site(args):
    for rel in export_site(args.out):
        print(f"  wrote {os.path.join(args.out, rel)}")
    print("  These files hold every device's MAC and IP, the rooms and the join/leave\n"
          "  history: publish them only behind a login.")


def cmd_serve(args):
    logs.service()
    srv = make_server(args)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n  stopped")


def make_server(args):
    """JSON API + dashboard pages for the browser and the companion app."""
    import http.server
    import json as _json

    payload = api_payload

    allow_write = getattr(args, "allow_write", False)
    if getattr(args, "lan", False):
        args.host = "0.0.0.0"
    local_only = args.host in ("127.0.0.1", "localhost", "::1")
    # Edits come from this machine, or from editor_groups members signed in
    # through the proxy (can_edit). Every other device can look, not change.
    # Category edits on the board: types, apps, and a room's floor and aliases.
    CATEGORY_PATHS = ("/api/type-add", "/api/type-edit", "/api/type-delete",
                      "/api/app-add", "/api/app-edit", "/api/app-delete", "/api/room-edit")
    BATTERY_PATHS = {"/api/battery-log": "add", "/api/battery-edit": "edit",
                     "/api/battery-delete": "delete", "/api/battery-device": "device"}
    # /api/traffic-run edits nothing, but it runs a capture over ssh with sudo
    # on another machine, so it takes the same gates as an edit.
    WRITE_PATHS = ("/api/name", "/api/forget", "/api/room", "/api/room-add", "/api/rename",
                   "/api/type", "/api/app", "/api/delete", "/api/room-delete",
                   "/api/link", "/api/link-add",
                   "/api/room-rename", "/api/traffic-run", "/api/carried", "/api/person", "/api/pair-dismiss",
                   "/api/refresh", "/api/source-set", "/api/source-credentials",
                   "/api/source-delete", "/api/source-copy", "/api/push",
                   *CATEGORY_PATHS, *BATTERY_PATHS)
    traffic_last = {"error": None, "at": None}     # how the last Run now ended
    agent_seen = [None]                  # when the agent last synced, for /api/summary
    # Accounts typed here for a source the Pi runs: held in this process's
    # memory only (never on disk, never in a file that syncs) until the Pi's
    # sources service collects them over the agent's link (/api/agent/creds),
    # at most RELAY_TTL seconds. relay_done: when each was collected.
    relay, relay_done, relay_lock = {}, {}, threading.Lock()
    RELAY_TTL = 600

    def relay_view():
        now_t = time.time()
        with relay_lock:
            for s in [s for s, v in relay.items() if v["exp"] < now_t]:
                del relay[s]
            for s in [s for s, t in relay_done.items() if now_t - t[0] > RELAY_TTL]:
                del relay_done[s]
            out = {s: {"state": "taken", "at": t[1]} for s, t in relay_done.items()}
            out.update({s: {"state": "waiting", "at": v["at"], "op": v["op"]}
                        for s, v in relay.items()})
        return out
    import hmac
    write_lock = threading.Lock()
    hosts = None                         # HostCheck, once the port is bound (below)
    # The agent (the Pi) connects to /api/agent/* with this token; unset, those
    # paths don't exist. `changed` wakes its stream after an edit made here.
    agent_secret = agent_token()
    # its own count: token misses never lock out edits
    agent_guard = MissGuard("agent tokens", "its agent sync")
    changed = threading.Condition()
    generation = [0]

    def bump():
        with changed:
            generation[0] += 1
            changed.notify_all()

    def _send(self, code, body, ctype):
        # No Access-Control-Allow-Origin: the pages are same-origin and the app
        # isn't a browser, so a CORS header would only let other websites open
        # in a browser on the LAN read the inventory through this machine's IP.
        self._status = code              # for the audit line (see do_POST)
        etag = ""
        if code == 200 and self.command == "GET":
            # A client that sends back the tag of what it has gets no body
            # when nothing changed (browsers do it by themselves).
            etag = 'W/"' + hashlib.sha256(body).hexdigest()[:32] + '"'
            if etag in (self.headers.get("If-None-Match") or ""):
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "private, no-cache")
                _security_headers(self)
                self.end_headers()
                return
        packed = (len(body) > 1400 and ctype.split(";")[0] in _PACKED
                  and "gzip" in (self.headers.get("Accept-Encoding") or ""))
        if packed:
            body = gzip.compress(body, 5)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if etag:
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "private, no-cache")     # ask every time
        if packed:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        _security_headers(self)
        self.end_headers()
        self.wfile.write(body)

    class Handler(http.server.BaseHTTPRequestHandler):
        # A client that opens a connection and then sends nothing (or a body
        # slower than this per read) is dropped, so it can't hold a thread.
        timeout = 30

        def log_message(self, *a):  # quiet: successes aren't logged (SD card)
            pass

        def send_error(self, code, *a, **kw):
            self._status = code
            super().send_error(code, *a, **kw)

        def log_request(self, code="-", size="-"):
            # Refusals and errors only: a 401/403/421/429 is a viewer trying to
            # edit or someone without the agent token, a 5xx is a bug. The query string is left
            # out; nothing secret travels in it, and it keeps lines short.
            # A garbled request is answered before headers/path exist.
            if str(code)[:1] in ("4", "5"):
                try:
                    who = _client_key(self.client_address[0], getattr(self, "headers", None) or {})
                    path = (getattr(self, "path", "") or "").split("?")[0]
                    log(f"serve: {who} {getattr(self, 'command', '-')} {path} -> {code}")
                except Exception:  # noqa: BLE001  (logging must never break a reply)
                    pass

        def _may_edit(self):
            return allow_write and can_edit(self.client_address[0], self.headers)[0]

        def _host_ok(self):
            """Answer only requests addressed to this machine: a page on another
            site that re-points its own name at us (DNS rebinding) sends its own
            name as Host, so it is refused for reads as well as writes."""
            if hosts.ok(self.headers.get("Host", "")):
                return True
            _send(self, 421, b'{"error":"unknown Host; use this machine\'s address"}',
                  "application/json")
            return False

        def send_response(self, *a, **kw):
            self._begun = True
            super().send_response(*a, **kw)

        def _answer(self, handle):
            """Run one request. A bug in it is logged, with where, and answered
            with a 500; before, the client just saw the connection close."""
            self._begun = False
            try:
                handle()
            except Exception as e:  # noqa: BLE001
                self.close_connection = True
                if self._begun and isinstance(e, (ConnectionError, TimeoutError)):
                    return                   # the client left during the reply
                path = self.path.split("?")[0]
                error(f"serve: {self.command} {path} failed: {logs.why(e)}")
                if not self._begun:
                    try:
                        _send(self, 500, b'{"error":"something went wrong on the server; '
                                         b'its log says what"}', "application/json")
                    except OSError:
                        pass                 # gone as well

        def do_GET(self):
            self._answer(self._do_get)

        def _do_get(self):
            if not self._host_ok():
                return
            path = self.path.split("?")[0]
            if path == "/api/agent/stream":
                if self._agent_ok():
                    self._agent_stream()
                return
            page = {"/": (_DASHBOARD, "devices"), "/index.html": (_DASHBOARD, "devices"),
                    "/rooms": (_ROOMS_PAGE, "rooms"), "/batteries": (_BATTERY_PAGE, "batteries"),
                    "/tree": (_TREE_PAGE, "tree"),
                    "/traffic": (_TRAFFIC_PAGE, "traffic"),
                    "/people": (_PEOPLE_PAGE, "people"),
                    "/status": (_STATUS_PAGE, "status"),
                    "/sources": (_SOURCES_PAGE, "sources"),
                    "/help": (_HELP_PAGE, "help"),
                    "/sync": (_SYNC_PAGE, "rooms")}.get(path)
            if page:
                # inject whether this visitor may edit, so the UI shows edit controls
                if self._may_edit():
                    html = render_page(*page, writable=True)
                elif allow_write:
                    # Host is one hosts.ok accepted; a sign-in URL means https (betty)
                    who = signed_in(self.client_address[0], self.headers)[0]
                    note = view_only_note(who, f"https://{self.headers.get('Host', '')}{self.path}")
                    html = render_page(*page, ro_note=note)
                else:
                    html = render_page(*page)
                _send(self, 200, html.encode(), "text/html; charset=utf-8")
                return
            if path == "/api/me":
                # what the app needs to show or hide its edit controls
                who = signed_in(self.client_address[0], self.headers)[0]
                _send(self, 200, _json.dumps({"can_edit": self._may_edit(),
                                              "user": who}).encode(), "application/json")
                return
            if path == "/api/battery":
                from urllib.parse import parse_qs, urlparse
                dev = (parse_qs(urlparse(self.path).query).get("device") or [""])[0]
                _send(self, 200, _json.dumps(api_battery(dev)).encode(), "application/json")
                return
            if path == "/api/ha-device":
                from urllib.parse import parse_qs, urlparse
                q = parse_qs(urlparse(self.path).query)
                d = ha_device_info(norm_mac((q.get("mac") or [""])[0]) if q.get("mac") else "",
                                   (q.get("name") or [""])[0])
                _send(self, 200, _json.dumps({"ha": d}).encode(), "application/json")
                return
            if path == "/api/history":
                from urllib.parse import parse_qs, urlparse
                mac = (parse_qs(urlparse(self.path).query).get("mac") or [""])[0]
                hist = api_history(mac)
                if hist is None:
                    _send(self, 400, b'{"error":"mac=AA:BB:CC:DD:EE:FF required"}',
                          "application/json")
                    return
                _send(self, 200, _json.dumps(hist).encode(), "application/json")
                return
            if path == "/api/help" or path.startswith("/api/help/"):
                data = api_help(path[len("/api/help/"):] if path != "/api/help" else None)
                if data is None:
                    self.send_error(404)
                    return
                _send(self, 200, _json.dumps(data).encode(), "application/json")
                return
            if path == "/api/push":      # who asked and the output: editors only
                local = _local_client(self.client_address[0], self.headers)
                data = api_push(editor=local or self._may_edit())
                _send(self, 200, _json.dumps(data).encode(), "application/json")
                return
            if path == "/api/sources":   # this Mac's own page sees stored account names
                data = api_sources(local=_local_client(self.client_address[0], self.headers),
                                   editor=self._may_edit(), relay=relay_view())
            elif path == "/api/events":  # ?limit=N; 0 is the whole history
                from urllib.parse import parse_qs, urlsplit
                n = (parse_qs(urlsplit(self.path).query).get("limit") or [""])[0]
                data = recent_events(int(n)) if n.isascii() and n.isdigit() else payload(path)
            else:
                data = payload(path)
            if data is None:
                self.send_error(404)
                return
            if path == "/api/traffic":
                data = dict(data, last_run=traffic_last)
            if path in ("/api/summary", "/api/status") and agent_seen[0]:
                # A server copy has no data of its own: say how fresh it is.
                # (The Pi holds the token too, but no agent syncs into it.)
                data = dict(data, agent_last_sync=agent_seen[0])
            _send(self, 200, _json.dumps(data).encode(), "application/json")

        def do_POST(self):
            """Every edit, and every refused one, leaves a line in audit.csv:
            who (this machine, a LAN address, the agent), what, and the answer."""
            self._status, self._raw, self._audit_detail = None, b"", ""
            self._answer(self._do_post)
            self._audit_post()

        def _audit_post(self):
            path = self.path.split("?")[0]
            if path not in WRITE_PATHS and path != "/api/agent/sync":
                return                   # unknown paths: the access log has them
            status = str(self._status or "")
            if not status.startswith("2"):
                # Edits that happened. Refusals stay in the access log: here
                # they could flood the file and rotate the real edits out of it.
                return
            if path == "/api/agent/sync" and (self._status != 200 or not self._audit_detail):
                # Only the agent's own imports of edits. Tokenless probes from
                # the internet (401/429) are in the access log; recording them
                # here would let a stranger push the real edits out of the file.
                return
            if path == "/api/agent/sync":
                who = _client_key(self.client_address[0], self.headers) + " (agent)"
            else:              # the signed-in editor's email, or "this machine"
                who = can_edit(self.client_address[0], self.headers)[1]
            target = ""
            try:
                req = _json.loads(self._raw or b"{}")
                if isinstance(req, dict):
                    target = next((str(req[k]) for k in AUDIT_KEYS if req.get(k)), "")
            except (ValueError, TypeError):
                pass
            audit(who, path.rsplit("/", 1)[-1], target, self._status or "-",
                  self._audit_detail)

        def _do_post(self):
            # Read the body before any reply: answering a client that is still
            # sending (e.g. a 401) makes the close look like a connection reset
            # to many HTTP clients, the app's included.
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            agent_call = self.path.split("?")[0] == "/api/agent/sync"
            # Over 1 MB only from the agent, and only once its token checks
            # out (with the same lockout as _agent_ok, so this is no way
            # around it): nobody else can make this server read a 64 MB body.
            if agent_call and n > 1_000_000:
                self.close_connection = True
                if not self._agent_ok():
                    return
            if not 0 <= n <= (64_000_000 if agent_call and agent_secret else 1_000_000):
                self.close_connection = True
                _send(self, 413, b'{"error":"body too large"}', "application/json")
                return
            try:
                raw = self.rfile.read(n) if n else b""
            except OSError:                  # it left, or stopped sending
                self.close_connection = True
                return
            if not agent_call:
                self._raw = raw          # for the audit line (agent bodies are big)
            if not self._host_ok():
                return
            path = self.path.split("?")[0]
            if agent_call:
                if self._agent_ok():
                    self._agent_sync(raw)
                return
            if path == "/api/agent/creds":
                if self._agent_ok():
                    self._agent_creds()
                return
            if path not in WRITE_PATHS:
                self.send_error(404)
                return
            if not allow_write:
                _send(self, 403, b'{"error":"read-only; start with --allow-write"}',
                      "application/json")
                return
            # CSRF defense for the state-changing write. Requiring a strict
            # application/json body forces a CORS preflight for any cross-origin
            # caller (which this server never approves), so a malicious page
            # cannot slip in a CORS-"simple" text/plain POST. As a second gate,
            # a present Origin must match our own host.
            ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if ctype != "application/json":
                _send(self, 415,
                      b'{"error":"Content-Type must be application/json"}',
                      "application/json")
                return
            origin = self.headers.get("Origin")
            if origin:
                from urllib.parse import urlparse
                if urlparse(origin).netloc != self.headers.get("Host", ""):
                    _send(self, 403, b'{"error":"cross-origin write rejected"}',
                          "application/json")
                    return
            # Who may edit, checked after the same-origin gates above.
            ok, _who = can_edit(self.client_address[0], self.headers)
            if not ok:
                msg = ("view only: you're signed in, but only the netinventory editors "
                       "group can make changes" if signed_in(self.client_address[0],
                                                             self.headers)[0]
                       else "view only: changes are made on this machine, or signed in "
                            "on net.aspl.net")
                _send(self, 403, _json.dumps({"error": msg, "view_only": True}).encode(),
                      "application/json")
                return
            try:
                req = _json.loads(raw or b"{}")
                if not isinstance(req, dict):
                    raise ValueError
            except (ValueError, TypeError):
                _send(self, 400, b'{"error":"bad JSON"}', "application/json")
                return
            if path == "/api/traffic-run":
                self._traffic_run(req)
                return                   # nothing changed: no agent wake-up
            if path == "/api/refresh":
                self._refresh(req)
                if self._status == 202:
                    bump()               # the request syncs on toward the scanner
                return
            if path in ("/api/source-credentials", "/api/source-delete", "/api/source-copy"):
                self._source_account(path, req)
                if self._status == 200:
                    bump()               # nodes.json says what this copy holds now
                return
            if path == "/api/push":
                try:
                    with write_lock:
                        rid = request_push(str(req.get("app") or ""), str(req.get("mode") or ""),
                                           req.get("apply") is True, str(req.get("device") or ""),
                                           req.get("create_areas") is True,
                                           can_edit(self.client_address[0], self.headers)[1] or "")
                except ValueError as e:
                    _send(self, 400, _json.dumps({"error": str(e)}).encode(), "application/json")
                    return
                self._audit_detail = f"{req.get('app')} {req.get('mode')}" + \
                    (" apply" if req.get("apply") is True else " preview")
                _send(self, 202, _json.dumps({"queued": True, "id": rid}).encode(), "application/json")
                bump()                   # on its way to the copy that runs the app
                return
            if path == "/api/source-set":
                with write_lock:
                    self._source_set(req)
                if self._status == 200:
                    bump()               # sources.csv syncs to the other copies
                return
            with write_lock:   # one read-modify-write of the CSVs at a time
                if path in BATTERY_PATHS:
                    self._battery(BATTERY_PATHS[path], req)
                elif path == "/api/name":
                    self._name(req)
                elif path == "/api/forget":
                    self._forget(req)
                elif path == "/api/carried":
                    self._carried(req)
                elif path == "/api/person":
                    self._person(req)
                elif path == "/api/pair-dismiss":
                    code, body = dismiss_pair(req.get("macs"))
                    _send(self, code, _json.dumps(body).encode(), "application/json")
                elif path == "/api/rename":
                    self._rename(req)
                elif path in ("/api/type", "/api/app", "/api/delete"):
                    self._edit(path, req)
                elif path in ("/api/link", "/api/link-add"):
                    self._link(path, req)
                elif path in CATEGORY_PATHS:
                    self._category(path, req)
                else:
                    self._room(path, req)
            bump()   # tell a connected agent to sync now

        def _refresh(self, req):
            """Check a source now (this copy runs it), or leave the request
            for the copy that does; '*' asks every copy to read all of its."""
            src = str(req.get("source") or "")
            if src != "*" and not refreshable(src):
                _send(self, 400, b'{"error":"unknown source"}', "application/json")
                return
            if src != "*" and check_node(src) == NODE:
                try:
                    h = refresh_source(src)
                except Exception as e:  # noqa: BLE001
                    _send(self, 500, _json.dumps({"error": str(e)[:300]}).encode(),
                          "application/json")
                    return
                _send(self, 200, _json.dumps({"ran": True, "state": h.get("state", ""),
                                              "message": h.get("message", "")}).encode(),
                      "application/json")
                return
            with write_lock:
                request_refresh(src, can_edit(self.client_address[0], self.headers)[1] or "")
            _send(self, 202, _json.dumps({"queued": True}).encode(), "application/json")

        def _agent_creds(self):
            """The Pi collects the accounts typed here for it; they're
            forgotten here as they go."""
            now_t = time.time()
            with relay_lock:
                items = [{"source": s, "op": v["op"], "fields": v.get("fields") or {},
                          "by": v["by"], "at": v["at"]}
                         for s, v in relay.items() if v["exp"] >= now_t]
                for it in items:
                    relay_done[it["source"]] = (now_t, now_stamp().replace(" ", "T"))
                relay.clear()
            for it in items:                 # names only, never values
                log(f"relay: the Pi collected {it['source']}'s account ({it['op']})")
            _send(self, 200, _json.dumps({"items": items}).encode(), "application/json")

        def _source_relay(self, path, src, req):
            """An account typed here for a source the Pi runs: checked, then
            held in memory until the Pi collects it (relay_take)."""
            if not (NODE == "web" and self._may_edit()):
                _send(self, 403, _json.dumps({"error": "accounts for the Pi are typed on "
                                              "net.aspl.net, signed in as an editor, or copied "
                                              "from the Mac's own dashboard"}).encode(),
                      "application/json")
                return
            have = set(sources_mod.load_nodes(NODES_JSON).get("hub", {})
                       .get("setup", {}).get(src) or [])
            item = {"op": "delete" if path == "/api/source-delete" else "set",
                    "at": now_stamp().replace(" ", "T"), "exp": time.time() + RELAY_TTL,
                    "by": can_edit(self.client_address[0], self.headers)[1] or ""}
            if item["op"] == "set":
                try:
                    item["fields"] = relay_check(src, req.get("fields") or {}, have)
                except ValueError as e:
                    _send(self, 400, _json.dumps({"error": str(e)[:300]}).encode(),
                          "application/json")
                    return
            with relay_lock:
                relay[src] = item
                relay_done.pop(src, None)
            self._audit_detail = (f"{src}: {item['op']} on the Pi, "
                                  + ", ".join(item.get("fields") or []))   # names only
            _send(self, 202, _json.dumps({"relayed": True, "to": node_label("hub")}).encode(),
                  "application/json")

        def _source_set(self, req):
            """Turn a source on or off, pause it, or note why (sources.csv)."""
            src = str(req.get("source") or "")
            if src not in source_catalog():
                _send(self, 400, b'{"error":"unknown source"}', "application/json")
                return
            enabled = req.get("enabled")
            if enabled is not None and not isinstance(enabled, bool):
                _send(self, 400, b'{"error":"enabled must be true or false"}', "application/json")
                return
            pause = req.get("pause")
            note = req.get("note")
            runs_on = req.get("runs_on")
            if runs_on is not None:
                # a copy that has said what it can do, and can't, is refused;
                # one not heard from yet may be picked ahead of its setup
                info = sources_mod.load_nodes(NODES_JSON).get(str(runs_on))
                if str(runs_on) == NODE:
                    info = dict(node_info(), node=NODE)
                ok, why = sources_mod.can_run(src, info) if info else (True, "")
                if not ok:
                    _send(self, 400, _json.dumps({"error": f"{node_label(str(runs_on))} "
                                                           f"can't run it: {why}"}).encode(),
                          "application/json")
                    return
            try:
                row = sources_mod.update(
                    SOURCES_CSV, src, enabled=enabled,
                    pause=None if pause is None else str(pause),
                    note=None if note is None else str(note),
                    runs_on=None if runs_on is None else str(runs_on),
                    who=can_edit(self.client_address[0], self.headers)[1] or "")
            except ValueError as e:
                _send(self, 400, _json.dumps({"error": str(e)}).encode(), "application/json")
                return
            run = sources_mod.runner(src, row)
            self._audit_detail = f"{src}: {sources_mod.state(row)} on {run}"
            _send(self, 200, _json.dumps({"state": sources_mod.state(row), "runs_on": run,
                                          "paused_until": row.get("PausedUntil", "")}).encode(),
                  "application/json")

        def _source_account(self, path, req):
            """Set up, delete or copy a source's account on this copy. Stored
            here only (the Keychain, or an owner-only credentials.json), never
            in a file that syncs. Who may: see may_set_credentials; copying
            to the Pi only from the Mac itself."""
            src = str(req.get("source") or "")
            if src not in source_catalog():
                _send(self, 400, b'{"error":"unknown source"}', "application/json")
                return
            local = _local_client(self.client_address[0], self.headers)
            target = str(req.get("node") or NODE)
            if target not in sources_mod.NODE_NAMES:
                _send(self, 400, b'{"error":"node: scanner, hub or web"}', "application/json")
                return
            if path != "/api/source-copy" and target != NODE:
                if target == "hub":
                    self._source_relay(path, src, req)
                else:
                    _send(self, 403, _json.dumps({"error": f"an account for {node_label(target)} "
                                                  "is set up on that copy"}).encode(),
                          "application/json")
                return
            if path == "/api/source-copy":
                if not (local and NODE == "scanner"):
                    _send(self, 403, b'{"error":"accounts are copied to the Pi from the Mac\'s '
                                     b'own dashboard"}', "application/json")
                    return
                try:
                    msg = copy_credentials_to_hub(src)
                except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as e:
                    _send(self, 400, _json.dumps({"error": str(e)[:300]}).encode(),
                          "application/json")
                    return
                self._audit_detail = f"copied {src}'s account to the Pi"
                _send(self, 200, _json.dumps({"copied": True, "message": msg}).encode(),
                      "application/json")
                return
            if not (allow_write and may_set_credentials(self.client_address[0], self.headers)):
                _send(self, 403, _json.dumps({"error": "accounts are set up on the copy that "
                                              "runs the source: the Mac's own dashboard, or "
                                              "signed in as an editor on the website"}).encode(),
                      "application/json")
                return
            try:
                if path == "/api/source-delete":
                    delete_source(src)
                    self._audit_detail = f"deleted {src}'s account"
                    _send(self, 200, b'{"deleted":true}', "application/json")
                    return
                saved = set_credentials(src, req.get("fields") or {})
            except ValueError as e:
                _send(self, 400, _json.dumps({"error": str(e)[:300]}).encode(),
                      "application/json")
                return
            self._audit_detail = f"{src}: stored " + ", ".join(saved)   # names, never values
            h = {}
            if refreshable(src):         # try it at once
                try:
                    h = refresh_source(src)
                except Exception as e:  # noqa: BLE001
                    h = {"state": "failing", "message": str(e)[:300]}
            _send(self, 200, _json.dumps({"saved": saved, "state": h.get("state", ""),
                                          "message": h.get("message", "")}).encode(),
                  "application/json")

        def _traffic_run(self, req):
            """Start a capture in the background; the page polls /api/traffic.
            Traffic assigned to another copy: ask it (its next check)."""
            if check_node("traffic") != NODE:
                with write_lock:
                    request_refresh("traffic", can_edit(self.client_address[0],
                                                        self.headers)[1] or "")
                bump()
                _send(self, 202, _json.dumps({"queued": True, "on": node_label(
                    check_node("traffic"))}).encode(), "application/json")
                return
            if not traffic_can_run():
                _send(self, 409, b'{"error":"this copy can\'t capture: set traffic_via '
                                 b'in its config"}', "application/json")
                return
            if traffic_running():
                _send(self, 409, b'{"error":"a capture is already running"}',
                      "application/json")
                return
            try:
                secs = max(30, min(int(req.get("seconds") or TRAFFIC_SECONDS), 600))
            except (TypeError, ValueError):
                secs = TRAFFIC_SECONDS

            def work():
                try:
                    run_traffic(secs, say=lambda m: None)
                    traffic_last.update(error=None, at=now_stamp())
                except TrafficError as e:
                    traffic_last.update(error=str(e)[:400], at=now_stamp())
                    warn(f"traffic: {e}")
                except Exception as e:  # noqa: BLE001  (a thread must say why it died)
                    traffic_last.update(error=f"{type(e).__name__}: {e}"[:400], at=now_stamp())
                    warn(f"traffic: {type(e).__name__}: {e}")

            threading.Thread(target=work, daemon=True).start()
            _send(self, 202, _json.dumps({"ok": True, "seconds": secs}).encode(),
                  "application/json")

        def _bearer(self):
            auth = self.headers.get("Authorization", "")
            return auth[7:] if auth.startswith("Bearer ") else ""

        def _agent_ok(self):
            """Bearer token from the agent, compared in constant time; wrong
            ones count toward a per-client lockout."""
            if not agent_secret:
                self.send_error(404)
                return False
            client = _client_key(self.client_address[0], self.headers)
            if agent_guard.locked(client):
                _send(self, 429, b'{"error":"too many bad tokens; try again later"}',
                      "application/json")
                return False
            given = self._bearer()
            if not hmac.compare_digest(given.encode(), agent_secret.encode()):
                # Only a wrong token is a guess. Counting requests with none
                # would let a stray probe from home (the Pi's own public IP
                # behind the router) lock the agent out.
                if given:
                    agent_guard.fail(client)
                _send(self, 401, b'{"error":"bad agent token"}', "application/json")
                return False
            return True

        def _agent_sync(self, raw):
            import zlib
            import sync
            try:
                if self.headers.get("Content-Encoding", "").lower() == "gzip":
                    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
                    raw = d.decompress(raw, 256_000_000)   # no decompression bombs
                    if d.unconsumed_tail:
                        raise ValueError("body too large")
                req = _json.loads(raw or b"{}")
                if not isinstance(req, dict):
                    raise ValueError("bad JSON")
                with write_lock:
                    if req.get("op") == "export":
                        out = sync.agent_export(DATA_DIR, req.get("have"))
                    elif req.get("op") == "import":
                        sync.agent_import(DATA_DIR, req.get("files"), req.get("expect"))
                        out = {"ok": True}
                        # scan data arrives every few minutes; only edits are audited
                        edits = sorted(set(req["files"]) - SCAN_FILES)
                        if edits:
                            self._audit_detail = "wrote " + ", ".join(edits)
                    else:
                        raise ValueError("op must be export or import")
                    agent_seen[0] = now_stamp()
            except sync.Conflict as e:
                _send(self, 409, _json.dumps({"error": f"{e} changed; sync again"}).encode(),
                      "application/json")
                return
            except (ValueError, TypeError, zlib.error) as e:
                _send(self, 400, _json.dumps({"error": str(e)[:200]}).encode(),
                      "application/json")
                return
            body = gzip.compress(_json.dumps(out).encode())
            self._status = 200
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            _security_headers(self)
            self.end_headers()
            self.wfile.write(body)

        def _agent_stream(self):
            """Server-sent events: 'sync' after an edit here, a comment every
            25s so both ends notice a dead link, closed after 10 minutes (the
            agent reconnects)."""
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.close_connection = True
            seen, end = generation[0], time.monotonic() + 600
            try:
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while time.monotonic() < end:
                    with changed:
                        changed.wait_for(lambda: generation[0] != seen, timeout=25)
                    if generation[0] != seen:
                        seen = generation[0]
                        self.wfile.write(b"event: sync\ndata: {}\n\n")
                    else:
                        self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
            except OSError:
                return

        def _battery(self, action, req):
            try:
                if action == "device":
                    d = set_battery_details(str(req.get("device", "")), req)
                    _send(self, 200, _json.dumps({"ok": True, "details": d}).encode(),
                          "application/json")
                    return
                e = battery_write(action, req)
            except ValueError as err:
                _send(self, 400, _json.dumps({"error": str(err)}).encode(), "application/json")
                return
            except KeyError as err:
                _send(self, 404, _json.dumps({"error": err.args[0]}).encode(), "application/json")
                return
            _send(self, 200, _json.dumps({"ok": True, "entry": e}).encode(), "application/json")

        def _category(self, path, req):
            """Add, edit or delete a type or an app, or edit a room's floor and
            aliases. Devices that used a renamed or deleted one follow."""
            import home
            arg = lambda k: str(req.get(k, ""))  # noqa: E731
            kind = path[len("/api/"):].split("-")[0]
            rows = home.load_home(HOME_CSV)
            try:
                if kind == "type":
                    types = home.load_types(TYPES_CSV)
                    if path == "/api/type-add":
                        out = {"type": home.add_type(types, arg("name"), bool(req.get("infra")))}
                    elif path == "/api/type-edit":
                        key, moved = home.edit_type(types, rows, arg("type"), arg("name"),
                                                    bool(req.get("infra")))
                        out = {"type": key, "moved": moved}
                    else:
                        out = {"moved": home.delete_type(types, rows, arg("type"), arg("to"))}
                    home.write_csv(TYPES_CSV, home.TYPE_FIELDS, types)
                elif kind == "app":
                    apps = home.load_apps(APPS_CSV)
                    if path == "/api/app-add":
                        out = {"key": home.add_app(apps, arg("label"), arg("portal"), arg("match"))}
                    elif path == "/api/app-edit":
                        out = {"key": home.edit_app(apps, arg("key"), arg("label"), arg("portal"),
                                                    arg("match"))}
                    else:
                        out = {"moved": home.delete_app(apps, rows, arg("key"))}
                    home.write_csv(APPS_CSV, home.APP_FIELDS, apps)
                else:                                   # /api/room-edit
                    rooms = home.load_rooms(ROOMS_CSV)
                    r = home.edit_room(rooms, arg("room"), arg("floor"), arg("aliases"))
                    home.write_csv(ROOMS_CSV, home.ROOM_FIELDS, rooms)
                    out = {"room": r["Room"], "floor": r["Floor"], "aliases": r["Aliases"]}
            except ValueError as e:
                _send(self, 400, _json.dumps({"error": str(e)}).encode(), "application/json")
                return
            if "moved" in out:
                home.write_csv(HOME_CSV, home.HOME_FIELDS, rows)
            _send(self, 200, _json.dumps({"ok": True, **out}).encode(), "application/json")

        def _edit(self, path, req):
            """Board type or app change, or deleting a device with no MAC."""
            import home
            rows = home.load_home(HOME_CSV)
            key = str(req.get("id", ""))
            try:
                if path == "/api/type":
                    ok = home.set_type(rows, list(load_master().values()), key,
                                       str(req.get("type", "")),
                                       home.load_types(TYPES_CSV)) is not None
                elif path == "/api/app":
                    ok = home.set_app(rows, list(load_master().values()), key,
                                      str(req.get("app", "")),
                                      home.load_apps(APPS_CSV)) is not None
                else:
                    ok = home.delete(rows, key)
            except ValueError as e:
                _send(self, 400, _json.dumps({"error": str(e)}).encode(), "application/json")
                return
            if not ok:
                msg = ("only devices with no MAC can be deleted" if path == "/api/delete"
                       else "unknown device")
                _send(self, 404, _json.dumps({"error": msg}).encode(), "application/json")
                return
            home.write_csv(HOME_CSV, home.HOME_FIELDS, rows)
            _send(self, 200, b'{"ok":true}', "application/json")

        def _link(self, path, req):
            """Board link: the hub a device connects through and its protocol
            ({"id", "via", "protocol"}), or a new device with no MAC under a
            hub ({"name", "via", "protocol", "room", "type"})."""
            import home
            arg = lambda k: str(req.get(k) or "")  # noqa: E731
            rows = home.load_home(HOME_CSV)
            master = list(load_master().values())
            try:
                if path == "/api/link-add":
                    row = home.add_linked(rows, master, arg("name"), arg("via"),
                                          arg("protocol"), arg("room"), arg("type"),
                                          home.load_rooms(ROOMS_CSV),
                                          home.load_types(TYPES_CSV))
                else:
                    row = home.set_link(rows, master, arg("id"), arg("via"), arg("protocol"))
            except ValueError as e:
                _send(self, 400, _json.dumps({"error": str(e)}).encode(), "application/json")
                return
            if row is None:
                _send(self, 404, b'{"error":"unknown device"}', "application/json")
                return
            home.write_csv(HOME_CSV, home.HOME_FIELDS, rows)
            _send(self, 200, _json.dumps({"ok": True, "id": home._key(row), "via": row["Via"],
                                          "protocol": row["Protocol"]}).encode(),
                  "application/json")

        def _rename(self, req):
            """Board rename: one friendly name for devices.csv, home.csv and
            app_rooms.csv. Naming-rule problems come back as warnings."""
            import home
            master = load_master()
            rows = home.load_home(HOME_CSV)
            app = home.load_app_rooms(APP_ROOMS_CSV)
            try:
                old, new_id = home.rename(rows, list(master.values()), app,
                                          str(req.get("id", "")), str(req.get("name", "")))
            except ValueError as e:
                _send(self, 400, _json.dumps({"error": str(e)}).encode(), "application/json")
                return
            save_master(master)
            write_reports(master)
            home.write_csv(HOME_CSV, home.HOME_FIELDS, rows)
            if app:
                home.write_csv(APP_ROOMS_CSV, home.APP_ROOM_FIELDS, app)
            if old and not new_id.startswith("name:"):
                people_follow_rename(old, new_id)
            row = next(h for h in rows if (h["Device"] or "name:" + h["Name"]) == new_id)
            rooms = home.load_rooms(ROOMS_CSV)
            warnings = home.name_problems(row["Name"], row["Room"], home.room_words(rooms))
            _send(self, 200, _json.dumps({"ok": True, "id": new_id, "name": row["Name"],
                                          "old": old, "warnings": warnings}).encode(),
                  "application/json")

        def _room(self, path, req):
            import home
            rooms = home.load_rooms(ROOMS_CSV)
            room = home.clean_room(str(req.get("room", "")))
            if path == "/api/room-add":
                if not room:
                    _send(self, 400, b'{"error":"room name required"}', "application/json")
                    return
                room = home.add_room(rooms, room)
                home.write_csv(ROOMS_CSV, home.ROOM_FIELDS, rooms)
                _send(self, 200, _json.dumps({"ok": True, "room": room}).encode(),
                      "application/json")
                return
            if path in ("/api/room-delete", "/api/room-rename"):
                rows = home.load_home(HOME_CSV)
                try:
                    if path == "/api/room-delete":
                        moved = home.delete_room(rooms, rows, room, str(req.get("to", "")))
                        result = {"ok": True, "moved": moved}
                    else:
                        moved = home.rename_room(rooms, rows, room, str(req.get("name", "")))
                        result = {"ok": True, "moved": moved,
                                  "room": home.clean_room(str(req.get("name", "")))}
                except ValueError as e:
                    _send(self, 400, _json.dumps({"error": str(e)}).encode(), "application/json")
                    return
                home.write_csv(HOME_CSV, home.HOME_FIELDS, rows)
                home.write_csv(ROOMS_CSV, home.ROOM_FIELDS, rooms)
                _send(self, 200, _json.dumps(result).encode(), "application/json")
                return
            canon = {r["Room"].lower(): r["Room"] for r in rooms}
            if room and room.lower() not in canon:
                _send(self, 400, b'{"error":"unknown room"}', "application/json")
                return
            room = canon.get(room.lower(), "")
            rows = home.load_home(HOME_CSV)
            row = home.set_room(rows, list(load_master().values()),
                                str(req.get("id", "")), room)
            if row is None:
                _send(self, 404, b'{"error":"unknown device"}', "application/json")
                return
            home.write_csv(HOME_CSV, home.HOME_FIELDS, rows)
            _send(self, 200, _json.dumps({"ok": True, "room": room}).encode(),
                  "application/json")

        def _name(self, req):
            # {"mac", "name"}, or {"macs": [...], "name"} to link several MACs
            # as one device (all or nothing).
            name = req.get("name", "")
            macs = req.get("macs") if "macs" in req else [req.get("mac", "")]
            if (not isinstance(macs, list) or not 1 <= len(macs) <= 8
                    or not all(isinstance(m, str) for m in macs) or not isinstance(name, str)):
                _send(self, 400, b'{"error":"mac or macs (1-8) and name required"}',
                      "application/json")
                return
            master = load_master()
            olds = [master[norm_mac(m)]["Device"] for m in macs if norm_mac(m) in master]
            # create=False: the UI only renames devices the scanner already knows
            if apply_name(master, macs, name, create=False) != len(macs):
                _send(self, 404, b'{"error":"unknown MAC"}', "application/json")
                return
            save_master(master)
            row = master[norm_mac(macs[0])]
            names_follow(master, olds, row["Device"])
            write_reports(master)
            _send(self, 200,
                  _json.dumps({"ok": True, "mac": row["MAC"], "name": row["Device"],
                               "macs": [master[norm_mac(m)]["MAC"] for m in macs]}).encode(),
                  "application/json")

        def _person(self, req):
            """People page edits: {"action": "assign", "person", "device"},
            {"action": "unassign", "device"}, {"action": "presence", "device", "on"}."""
            import people
            rows = people.load(PEOPLE_CSV)
            act, dev = req.get("action"), str(req.get("device", ""))
            try:
                if act == "assign":
                    known = {r["Device"] for r in load_master().values() if r["Device"]}
                    if dev not in known:
                        raise LookupError("unknown device")
                    people.assign(rows, req.get("person", ""), dev)
                elif act == "unassign":
                    if not people.unassign(rows, dev):
                        raise LookupError("that device has no owner")
                elif act == "presence":
                    if not people.set_presence(rows, dev, bool(req.get("on"))):
                        raise LookupError("that device has no owner")
                else:
                    raise ValueError("action must be assign, unassign or presence")
            except ValueError as e:
                _send(self, 400, _json.dumps({"error": str(e)}).encode(), "application/json")
                return
            except LookupError as e:
                _send(self, 404, _json.dumps({"error": str(e)}).encode(), "application/json")
                return
            people.save(PEOPLE_CSV, rows)
            _send(self, 200, b'{"ok":true}', "application/json")

        def _carried(self, req):
            """A carried name (carry_names): {"mac", "action": "confirm"} keeps
            it, "undo" clears it; either way the unconfirmed note goes."""
            code, body = settle_carried(req.get("mac", ""), req.get("action", ""))
            _send(self, code, _json.dumps(body).encode(), "application/json")

        def _forget(self, req):
            code, body = forget_device(req.get("mac", ""))
            _send(self, code, _json.dumps(body).encode(), "application/json")

    class Server(http.server.ThreadingHTTPServer):
        def handle_error(self, request, client_address):
            e = sys.exc_info()[1]
            if not isinstance(e, (ConnectionError, TimeoutError)):
                error(f"serve: a connection failed: {logs.why(e)}")

    srv = Server((args.host, args.port), Handler)
    hosts = HostCheck(args.host)
    print(f"  netinventory API on http://{args.host}:{args.port}  "
          f"(/, /rooms, /batteries, /api/devices, /api/summary, /api/alerts, /api/events, "
          f"/api/board, /api/batteries, /api/battery?device=)")
    eg = editor_groups()
    print(f"  writes: {'ENABLED' if allow_write else 'disabled (read-only)'}"
          + ("; from this machine" + (f" and {len(eg)} editor group(s) via the sign-in proxy"
                                      if eg else "") if allow_write else ""))
    if not local_only:
        ip = _lan_ip()
        print(f"  on your network: http://{ip or '<this-mac-ip>'}:{args.port}/batteries")
        print("  ! the inventory is readable by anyone on the LAN (they can't edit)")
    if NODE == "web" and not getattr(args, "no_worker", False):
        # the website runs the sources assigned to it (the Sources page)
        threading.Thread(target=_web_worker, args=(bump,), daemon=True).start()
        print("  running the sources assigned to the website")
    return srv


def _web_worker(on_change):
    clocks = {}
    while True:
        try:
            node_pass(clocks, on_change=on_change)
        except Exception as e:  # noqa: BLE001  (the worker must outlive any one failure)
            warn(f"sources: {e}")
        time.sleep(60)


def cmd_alerts(args):
    master = load_master()
    enrich_vendors(master)
    alerts = evaluate_alerts(master)
    if args.rule:
        alerts = [a for a in alerts if a["rule"] == args.rule]
    if not alerts:
        print("  no alerts")
        return
    icon = {"high": "!!", "med": "! ", "low": "· "}
    for a in alerts:
        print(f"  {icon.get(a['severity'], '  ')} [{a['rule']}] {a['device']:26} "
              f"{a['ip']:15} {a['mac']}  {a['band']}")
    print(f"\n  {len(alerts)} alert(s). Filter with --rule <id>; "
          f"rules: {', '.join(r[0] for r in ALERT_RULES)}")
    if args.notify:
        highs = [a for a in alerts if a["severity"] == "high"]
        for a in highs[:5]:
            notify("Network alert", f"{a['desc']}: {a['device']} ({a['ip'] or a['mac']})")


def cmd_backup(args):
    import status
    if not args.list:
        if not backup_pass():
            sys.exit("  ! nothing backed up")
    kept = status.list_backups(BACKUP_DIR)
    for b in kept:
        print(f"  {b['date']}  {b['bytes'] // 1024:>6} KB  {os.path.join(BACKUP_DIR, b['file'])}")
    if kept and args.list:
        print("  newest holds: " + ", ".join(status.backup_contents(BACKUP_DIR, kept[0]["date"])))
    if not kept:
        print(f"  no backups in {BACKUP_DIR}")


def cmd_source(args):
    """List the data sources, or turn one off, on, pause, resume or note it."""
    import health
    import sources
    act, src = args.action, args.source
    if act == "list":
        off = sources_off()
        hl = {h["source"]: h for h in health.summary(SOURCE_HEALTH, off=off)}
        rows = sources.load(SOURCES_CSV)
        for s in source_catalog():
            st = sources.state(rows.get(s))
            if st == "paused":
                st = "paused until " + rows[s]["PausedUntil"].replace("T", " ")[:16]
            h = hl.get(s) or {}
            print(f"  {health.label(s)[:26]:26} {s:12} {st:24} "
                  f"{sources.runner(s, rows.get(s)):8} {h.get('state', '-'):8} "
                  + (rows.get(s, {}).get("Note") or ""))
        return
    if src not in source_catalog():
        print(f"  unknown source '{src}'. Options: {', '.join(source_catalog())}")
        return
    kw = {"on": {"enabled": True}, "off": {"enabled": False}, "resume": {"pause": ""},
          "pause": {"pause": args.value or "1d"}, "note": {"note": args.value or ""},
          "runs-on": {"runs_on": args.value or "scanner"}}[act]
    try:
        row = sources.update(SOURCES_CSV, src, who="this machine", **kw)
    except ValueError as e:
        print(f"  ! {e}")
        return
    st = sources.state(row)
    print(f"  {src}: {st}, on {node_label(sources.runner(src, row))}"
          + (f" until {row['PausedUntil']}" if st == "paused" else "")
          + (f" ({row['Note']})" if row.get("Note") else ""))


def cmd_restore(args):
    import status
    try:
        done = status.restore(DATA_DIR, BACKUP_DIR, args.date, backup_files(),
                              only=args.files or None)
    except (ValueError, OSError) as e:
        sys.exit(f"  ! {e}")
    print(f"  restored from {args.date}: " + ", ".join(done))
    print("  What was there before is in today's backup. Edits restored here reach the\n"
          "  other copies at the next sync; restart the watch if it was running.")


def cmd_history(args):
    hist = device_history(args.query)
    cur = [r for r in load_master().values()
           if args.query.lower() in " ".join(
               [r["Device"], r["Hostname"], r["MAC"], r["IP"]]).lower()]
    if cur:
        print("  current inventory:")
        for r in cur:
            print(f"    {r['Device'] or '(unnamed)':26} {r['IP']:15} {r['MAC']}  "
                  f"{r['Status']}  first={r['FirstSeen'][:10]} last={r['LastSeen']}")
    print(f"\n  join events ({len(hist)}):" if hist else "\n  no join events logged")
    for r in hist:
        print(f"    {r.get('Timestamp', '')}  {r.get('Event', '')}  "
              f"{r.get('IP', '')}  {r.get('MAC', '')}  {r.get('Band', '')}")


def cmd_show(args):
    master = load_master()
    q = (args.query or "").lower()
    rows = sorted(master.values(), key=lambda r: ip_key(r["IP"]))
    for r in rows:
        # query matches name / hostname / MAC / connection (e.g. "5 ghz", "wired")
        hay = " ".join([r["Device"], r["Hostname"], r["MAC"], r["Link"],
                        link_class(r["Link"])]).lower()
        if q and q not in hay:
            continue
        print(f"{r['IP']:15} {band(r['Link']) or '—':9} {r['Device'] or '(unnamed)':28} "
              f"{r['MAC']:18} {r['Status']:8} {r['Vendor'][:22]:22} {r['Hostname']}")


def main():
    p = argparse.ArgumentParser(description="home network device inventory")
    sub = p.add_subparsers(dest="cmd", required=True)

    u = sub.add_parser("update", help="gather sources, merge, write reports")
    u.add_argument("--scan", action="store_true", help="run local subnet scan")
    u.add_argument("--no-sweep", action="store_true", help="skip nmap, use existing ARP cache")
    u.add_argument("--router", action="store_true", help="scrape the Xfinity gateway")
    u.add_argument("--no-ssdp", action="store_true", help="skip SSDP/UPnP name discovery")
    u.add_argument("--no-mdns", action="store_true", help="skip mDNS/DNS-SD name discovery")
    u.add_argument("--cloud", action="store_true",
                   help="also pull names from configured smart-home clouds")
    u.add_argument("--auto-name", action="store_true",
                   help="fill blank friendly names from high-quality discovered names")
    u.add_argument("--notify", action="store_true",
                   help="macOS notification when a new device joins")
    u.add_argument("--fingerprint", action="store_true",
                   help="active-fingerprint new joins + unnamed online devices")
    u.add_argument("--fp-fast", action="store_true", help="fingerprint: ports only (skip -sV)")
    u.add_argument("--fp-limit", type=int, default=10,
                   help="max devices to fingerprint per run (default 10)")
    u.add_argument("--import-csv", nargs="?", const=DEFAULT_IMPORT, default=None,
                   metavar="PATH", help=f"import old export (default {DEFAULT_IMPORT})")
    u.set_defaults(func=cmd_update)

    w = sub.add_parser("watch", help="poll on an interval and alert when a new device joins")
    w.add_argument("--interval", type=int, default=300, help="seconds between polls (default 300)")
    w.add_argument("--no-router", action="store_true", help="local scan only (skip gateway)")
    w.add_argument("--no-sweep", action="store_true", help="skip nmap, use existing ARP cache")
    w.add_argument("--no-ssdp", action="store_true", help="skip SSDP/UPnP name discovery")
    w.add_argument("--no-mdns", action="store_true", help="skip mDNS/DNS-SD name discovery")
    w.add_argument("--notify", action="store_true", help="macOS notification on new device")
    w.add_argument("--once", action="store_true", help="run a single poll and exit")
    w.add_argument("--email", action="store_true",
                   help="email new devices, IP/hostname changes, and devices "
                        f"back after {STALE_DAYS}+ days away (set up with set-email)")
    w.add_argument("--no-monitor", action="store_true",
                   help="skip the device monitors (monitors.csv) each poll")
    w.add_argument("--sync", metavar="TARGET",
                   help="merge edits with this copy (user@host[:path]) every sync_every "
                        "(default 15m); default: sync_target from the config")
    w.set_defaults(func=cmd_watch)

    mo = sub.add_parser("monitor", help="alert when a device stays offline or its battery "
                                        "runs low (monitors.csv)")
    mo.add_argument("action", nargs="?", default="list",
                    choices=["list", "on", "off", "check", "suggest", "batteries"],
                    help="list (default); on/off \"Device\": toggle (on adds it); "
                         "check: one low-bandwidth pass; suggest: propose monitors; "
                         "batteries: every battery the clouds report")
    mo.add_argument("device", nargs="?", help="on/off: device name")
    mo.add_argument("--offline", metavar="DURATION",
                    help="on: alert after this long offline (30m, 2h, 1d; 'off' = never)")
    mo.add_argument("--battery", metavar="PCT",
                    help="on: alert at or below this battery percent ('off' = never)")
    mo.add_argument("--check", help="on: ping | tcp:PORT | cloud | ble | none")
    mo.add_argument("--match", help="on: cloud reading to use, provider=name "
                                    "(e.g. flume=Flume Sensor)")
    mo.add_argument("--apply", action="store_true", help="suggest: add them to monitors.csv")
    mo.add_argument("--email", action="store_true", help="check: email alerts")
    mo.add_argument("--notify", action="store_true", help="check: macOS notifications")
    mo.add_argument("--cloud-now", action="store_true",
                    help="check: ask the battery clouds now, not on the hourly schedule")
    mo.add_argument("--no-cloud", action="store_true", help="check: network probes only")
    mo.add_argument("--quiet", action="store_true", help="check: print alerts only")
    mo.set_defaults(func=cmd_monitor)

    bt = sub.add_parser("battery", help="battery changes and levels (battery_log.csv)")
    bt.add_argument("action", nargs="?", default="list",
                    choices=["list", "log", "history", "edit", "delete", "backfill"],
                    help="list (default); log \"Device\": record a change; history \"Device\"; "
                         "edit/delete --id <entry id>; backfill: fill level history from "
                         "Home Assistant's recorder (--days, --dry-run)")
    bt.add_argument("device", nargs="?", help="log/history: device name")
    bt.add_argument("--event", help="replaced (default) | charged | checked | note")
    bt.add_argument("--type", help="battery type, e.g. '2x CR123A'")
    bt.add_argument("--level", help="level in percent at the time")
    bt.add_argument("--date", help="YYYY-MM-DD (default today)")
    bt.add_argument("--note", help="notes")
    bt.add_argument("--id", help="edit/delete: the entry id (shown by history)")
    bt.add_argument("--days", type=int, help="backfill: how far back (default 10)")
    bt.add_argument("--dry-run", action="store_true", help="backfill: show, don't write")
    bt.set_defaults(func=cmd_battery)
    se = sub.add_parser("set-email", help="store SMTP settings for email alerts in Keychain")
    se.set_defaults(func=cmd_set_email)

    n = sub.add_parser("name", help="assign MAC(s) to a friendly device name")
    n.add_argument("device")
    n.add_argument("macs", nargs="+")
    n.set_defaults(func=cmd_name)

    hm = sub.add_parser("home", help="rooms, types and canonical names "
                                     "(docs/home-standard.md)")
    hm.add_argument("action", choices=["rooms", "draft", "check", "push"],
                    help="rooms: import rooms from an app into rooms.csv; "
                         "draft: add unclassified devices to home.csv; "
                         "check: validate rooms.csv + home.csv; "
                         "push: rename devices in an app to netinventory's names")
    hm.add_argument("--from", "--to", dest="source",
                    choices=["tuya", "kasa", "ha", "smartthings"], default="tuya",
                    help="app for rooms (--from tuya) or push (--to tuya|kasa|ha|smartthings; "
                         "smartthings sets rooms only); default tuya")
    hm.add_argument("--create-areas", action="store_true",
                    help="push --to ha: create HA areas for rooms it does not have")
    hm.add_argument("--device", help="push: only this device (old or new name)")
    hm.add_argument("--dry-run", action="store_true", help="push: show, change nothing")
    hm.add_argument("--rooms-only", action="store_true",
                    help="push: set rooms/areas only; never rename a device in the app")
    hm.set_defaults(func=cmd_home)

    r = sub.add_parser("report", help="rebuild reports from devices.csv")
    r.set_defaults(func=cmd_report)

    sp = sub.add_parser("set-router-password", help="store router login in macOS Keychain")
    sp.add_argument("--user", help="router username (default admin)")
    sp.set_defaults(func=cmd_set_router_password)

    wf = sub.add_parser("wifi-scan", help="classify a Wi-Fi survey as mine vs neighbor")
    wf.add_argument("file", nargs="?", default="-",
                    help="scan file (default: read pasted text from stdin)")
    wf.add_argument("--add-mine", action="store_true",
                    help="add BSSIDs identified as mine into the inventory")
    wf.set_defaults(func=cmd_wifi_scan)

    fp = sub.add_parser("fingerprint", help="probe ports/banners to identify unknown devices")
    fp.add_argument("target", nargs="?", help="IP or MAC (default: unnamed online devices)")
    fp.add_argument("--fast", action="store_true", help="port scan only, skip -sV service detection")
    fp.add_argument("--limit", type=int, default=8, help="max devices when scanning all (default 8)")
    fp.add_argument("--apply", action="store_true", help="write findings to each device's Notes")
    fp.set_defaults(func=cmd_fingerprint)

    pr = sub.add_parser("pairs", help="show MACs likely to be the same device (wired+wifi)")
    pr.add_argument("--by-mac", action="store_true",
                    help="also use the looser same-OUI sequential-MAC heuristic")
    pr.add_argument("--apply", action="store_true", help="assign each group one shared name")
    pr.set_defaults(func=cmd_pairs)

    cl = sub.add_parser("cloud", help="pull device names from smart-home clouds")
    cl.add_argument("providers", nargs="*",
                    help="tuya wyze blink smartthings govee apple (default: all configured)")
    cl.set_defaults(func=cmd_cloud)

    sc = sub.add_parser("set-cloud", help="store a cloud connector's credentials in Keychain")
    sc.add_argument("provider", help="tuya | wyze | blink | smartthings | govee | apple")
    sc.set_defaults(func=cmd_set_cloud)

    bl = sub.add_parser("blink-login", help="interactive Blink 2FA login (run in a terminal)")
    bl.set_defaults(func=cmd_blink_login)
    gl = sub.add_parser("govee-login", help="log in to the Govee app API, entering the "
                                            "emailed code if asked (run in a terminal)")
    gl.set_defaults(func=cmd_govee_login)

    bk = sub.add_parser("blink-locate",
                        help="wake each Blink camera in turn to learn its MAC/IP")
    bk.add_argument("camera", nargs="*", help="Blink camera name(s); default all")
    bk.add_argument("--wait", type=int, default=45,
                    help="seconds to watch for the camera after waking it (default 45)")
    bk.add_argument("--settle", type=int, default=90,
                    help="max seconds to wait for it to sleep before the next (default 90)")
    bk.add_argument("--apply", action="store_true",
                    help="write the Blink names into devices.csv by MAC")
    bk.add_argument("--via", help="user@host to run a root ARP sweep on (passwordless "
                                  "sudo + nmap there), e.g. the Raspberry Pi")
    bk.add_argument("--key", help="ssh key for --via")
    bk.set_defaults(func=cmd_blink_locate)

    tr = sub.add_parser("traffic", help="sample the network: services by bandwidth, top "
                                        "broadcast senders, broadcast misconfigurations")
    tr.add_argument("--seconds", type=int, default=120, help="how long to listen (default 120)")
    tr.add_argument("--iface", help="interface (default: the one with the default route)")
    tr.add_argument("--via", help="user@host to capture on (passwordless sudo + python3), "
                                  "e.g. the Pi; 'local' overrides traffic_via in the config")
    tr.add_argument("--key", help="ssh key for --via (default: sync_key)")
    tr.add_argument("--pcap", help="analyse a saved pcap (tcpdump -w) instead of listening")
    tr.add_argument("--top", type=int, default=12, help="rows per table (default 12)")
    tr.add_argument("--json", action="store_true", help="print the raw stats as JSON")
    tr.set_defaults(func=cmd_traffic)

    s = sub.add_parser("show", help="print current inventory")
    s.add_argument("query", nargs="?")
    s.set_defaults(func=cmd_show)

    al = sub.add_parser("alerts", help="evaluate alert rules against the inventory")
    al.add_argument("--rule", help="show only this rule id")
    al.add_argument("--notify", action="store_true", help="macOS notification for high alerts")
    al.set_defaults(func=cmd_alerts)

    bk = sub.add_parser("backup", help="back up the household's files now (watch does "
                                       "this daily), or --list the backups")
    bk.add_argument("--list", action="store_true", help="list backups and what's in the newest")
    bk.set_defaults(func=cmd_backup)
    rs = sub.add_parser("restore", help="put a day's backup back (stop the watch first)")
    rs.add_argument("date", help="the backup's date, YYYY-MM-DD (see: netinv backup --list)")
    rs.add_argument("files", nargs="*", help="only these files (default: all of them)")
    rs.set_defaults(func=cmd_restore)

    so = sub.add_parser("source", help="list data sources, or turn one off/on, pause it, "
                                        "note why (the Sources page does the same)")
    so.add_argument("action", choices=["list", "on", "off", "pause", "resume", "note",
                                       "runs-on"])
    so.add_argument("source", nargs="?", default="", help="e.g. tuya, gateway, ble")
    so.add_argument("value", nargs="?", default="",
                    help="pause: 1h, 1d (default), 1w or an ISO time; note: the text; "
                         "runs-on: scanner, hub or web")
    so.set_defaults(func=cmd_source)
    sr = sub.add_parser("sources-run", help="run the sources assigned to this copy (the Pi's "
                                            "netinventory-sources service)")
    sr.add_argument("--once", action="store_true", help="one round, then exit")
    sr.add_argument("--force", action="store_true", help="even on the scanner")
    sr.set_defaults(func=cmd_sources_run)

    ai = sub.add_parser("apple-import", help="update the saved Apple devices from a Name;Model;Owner CSV "
                                             "read off Apple's device pages")
    ai.add_argument("file", help="the CSV")
    ai.add_argument("--apply", action="store_true", help="save it (default: preview)")
    ai.set_defaults(func=cmd_apple_import)

    h = sub.add_parser("history", help="join history + current record for a device")
    h.add_argument("query", help="MAC or name substring")
    h.set_defaults(func=cmd_history)

    sv = sub.add_parser("serve", help="read-only JSON API + dashboard (for a GUI/iOS app)")
    sv.add_argument("--host", default="127.0.0.1", help="bind host (default localhost)")
    sv.add_argument("--port", type=int, default=8787, help="port (default 8787)")
    sv.add_argument("--allow-write", action="store_true",
                    help="let the dashboard/app rename devices, move them between rooms "
                         "and log battery changes (default: read-only)")
    sv.add_argument("--lan", action="store_true",
                    help="serve to the whole network (same as --host 0.0.0.0); "
                         "other devices can look but not edit")
    sv.set_defaults(func=cmd_serve)

    ex = sub.add_parser("export-site", help="write a read-only static copy of the "
                        "dashboard, room board and batteries (for ./deploy-betty.sh)")
    ex.add_argument("out", help="directory to write into")
    ex.set_defaults(func=cmd_export_site)

    sy = sub.add_parser("sync", help="merge edits with another copy (user@host[:path] or a "
                                     "directory); battery log, monitors, rooms, names, notes")
    sy.add_argument("target", nargs="?", help="default: sync_target from ~/.netinv/config")
    sy.add_argument("--dry-run", action="store_true", help="show what would change")
    sy.add_argument("--scanner", action="store_true",
                    help="this copy scans: its scan data, monitor state and events replace "
                         "the target's (default: sync_scanner from the config)")
    sy.set_defaults(func=cmd_sync, action="sync")
    ag = sub.add_parser("agent", help="keep in step with a server copy over one outbound "
                                      "HTTPS connection (agent_url, e.g. https://net.aspl.net)")
    ag.add_argument("url", nargs="?", help="server copy (default: agent_url from the config)")
    ag.add_argument("--every", help="sync at least this often (default: agent_every, 5m)")
    ag.add_argument("--once", action="store_true", help="sync once and exit")
    ag.set_defaults(func=cmd_agent)
    at = sub.add_parser("agent-token", help="show whether the agent token is set, or "
                                            "--generate one (copy it with creds-export)")
    at.add_argument("--generate", action="store_true", help="make and store a new token")
    at.set_defaults(func=cmd_agent_token)
    for name, act in (("sync-export", "export"), ("sync-import", "import")):
        x = sub.add_parser(name, help=f"(used by sync over ssh) {act} this copy's synced files")
        x.set_defaults(func=cmd_sync, action=act, target=None, dry_run=False)
    for name, act in (("creds-export", "export"), ("creds-import", "import")):
        x = sub.add_parser(name, help=f"(used by deploy.sh --copy-credentials) {act} "
                                      "stored credentials as JSON on a pipe")
        x.set_defaults(func=cmd_creds, action=act)
        if act == "export":
            x.add_argument("--only", default="",
                           help="only these providers, comma-separated (e.g. agent,serve for a "
                                "server copy that scans nothing); also skips login-token files")

    args = p.parse_args()
    # Under launchd, systemd or docker stdout is a pipe, which Python fills in
    # 8 KB blocks: a warning could wait hours, or die with the process.
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass
    args.func(args)


# The copy this process is (scanner, hub or web): see _infer_node.
NODE = _infer_node()
sources_mod.NODE = NODE
if NODE in ("web", "hub"):
    # accounts here can come from the website: account URLs are fetched over
    # https from public addresses only, pinned to the address checked, every
    # redirect checked (connectors._open_account_url). The Pi reads Home
    # Assistant on the home network (its URL checked when it arrives:
    # check_relayed_url).
    __import__("connectors").PUBLIC_ONLY = True
    __import__("connectors").HA_ON_LAN = NODE == "hub"


if __name__ == "__main__":
    main()
