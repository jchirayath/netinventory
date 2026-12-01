"""People and who's home (people.csv: Person;Device;Presence).

A person owns devices. The ones marked Presence=yes (their phone and
watch, by default) say whether they're home: online now, or gone for less
than GAP_MIN (a phone asleep drops off Wi-Fi for minutes at a time). Their
online periods, merged across devices and over those short gaps, give
arrival and departure times. Pure functions; netinv.py feeds them rows and
online spans and serves /api/people.
"""
import datetime as dt
import re

import store

FIELDS = ("Person", "Device", "Presence")
GAP_MIN = 30
MAX_NAME = 40
# Devices that travel with a person count for home/away by default.
_CARRIED = re.compile(r"phone|watch|pixel|galaxy|ipad|tablet|android", re.I)


def load(path):
    return store.read_rows(path, FIELDS)


def save(path, rows):
    store.write_rows(path, FIELDS, rows)


def _same(a, b):
    import home
    return home.same_name(a).lower() == home.same_name(b).lower()


def persons(rows):
    """Person names in the order first listed."""
    return list(dict.fromkeys(r["Person"] for r in rows if r["Person"]))


def travels(device, category=""):
    """Whether a device goes where its owner goes (phone, watch, tablet)."""
    return bool(_CARRIED.search(device) or "phone" in (category or "").lower())


def clean_person(name):
    name = re.sub(r"\s+", " ", str(name or "")).strip()
    if not name or len(name) > MAX_NAME or re.search(r"[;\n\r\"<>]", name):
        raise ValueError(f"a person's name is 1-{MAX_NAME} characters, without ; \" < >")
    return name


def assign(rows, person, device, presence=None):
    """Give device to person (moving it from anyone else). Returns the row."""
    person = clean_person(person)
    device = str(device or "").strip()
    if not device:
        raise ValueError("pick a device")
    rows[:] = [r for r in rows if not _same(r["Device"], device)]
    row = {"Person": person, "Device": device,
           "Presence": "yes" if (travels(device) if presence is None else presence) else "no"}
    rows.append(row)
    return row


def unassign(rows, device):
    n = len(rows)
    rows[:] = [r for r in rows if not _same(r["Device"], device)]
    return len(rows) < n


def set_presence(rows, device, on):
    for r in rows:
        if _same(r["Device"], device):
            r["Presence"] = "yes" if on else "no"
            return True
    return False


def merge_spans(spans, now, gap_min=GAP_MIN):
    """Online periods [(start, end|None)] from several devices -> one list,
    overlaps and gaps under gap_min joined (end None = still online)."""
    gap = dt.timedelta(minutes=gap_min)
    out = []
    for a, b in sorted(spans, key=lambda s: s[0]):
        if out:
            pa, pb = out[-1]
            if pb is None or a <= pb + gap:
                out[-1] = (pa, None if (pb is None or b is None) else max(pb, b))
                continue
        out.append((a, b))
    return out


def state(merged, now, gap_min=GAP_MIN):
    """(home, since): home if online now or gone under gap_min; since is
    when they arrived (home) or left (away); None if never seen."""
    if not merged:
        return False, None
    a, b = merged[-1]
    if b is None or now - b <= dt.timedelta(minutes=gap_min):
        return True, a
    return False, b
