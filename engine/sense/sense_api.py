"""Shared helpers for the Sense tools in this folder.

Credentials live outside the repo in ~/.sense/sense.json (mode 600, override
with SENSE_CREDS). It holds email, password and device_id, plus the
access_token, user_id and monitor_id that sign_in() refreshes. Nothing here
prints a credential, and error messages never include a URL with a token.

Data goes to DATA: ./data next to this file, or SENSE_DATA if set. The data
folder is gitignored, because this repo is public and Sense readings show when
people are home.
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://api.sense.com/apiservice/api/v1/"
CREDS = Path(os.environ.get("SENSE_CREDS", Path.home() / ".sense" / "sense.json"))
DATA = Path(os.environ.get("SENSE_DATA", Path(__file__).resolve().parent / "data"))


def data_dir(*parts):
    """Return DATA/parts, creating it. DATA ignores itself in git."""
    DATA.mkdir(parents=True, exist_ok=True)
    guard = DATA / ".gitignore"
    if not guard.exists():
        guard.write_text("# Sense readings are private household data: never commit.\n*\n")
    p = DATA.joinpath(*parts)
    p.mkdir(parents=True, exist_ok=True)
    return p


def load_creds():
    return json.loads(CREDS.read_text())


def _save_creds(c):
    tmp = CREDS.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(c, f)
    os.replace(tmp, CREDS)


def sign_in(c=None):
    """Sign in with the stored email and password; save the fresh token."""
    c = c or load_creds()
    body = urllib.parse.urlencode({"email": c["email"], "password": c["password"]}).encode()
    req = urllib.request.Request(API + "authenticate", data=body, headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "x-sense-device-id": c["device_id"]})
    try:
        a = json.loads(urllib.request.urlopen(req, timeout=60).read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Sense sign-in refused ({e.code})") from None
    c.update(access_token=a["access_token"], user_id=a["user_id"],
             monitor_id=a["monitors"][0]["id"])
    if a.get("refresh_token"):
        c["refresh_token"] = a["refresh_token"]
    _save_creds(c)
    return c


class Sense:
    def __init__(self):
        self.c = load_creds()
        if not self.c.get("access_token"):
            self.c = sign_in(self.c)

    @property
    def monitor_id(self):
        return self.c["monitor_id"]

    @property
    def user_id(self):
        return self.c["user_id"]

    def get(self, path, retries=3):
        """GET API+path as JSON. Signs in again once on 401; retries 5xx."""
        signed_in_again = False
        for attempt in range(retries + 1):
            req = urllib.request.Request(API + path, headers={
                "Authorization": "bearer " + self.c["access_token"],
                "x-sense-device-id": self.c["device_id"],
                "Accept": "application/json"})
            try:
                return json.loads(urllib.request.urlopen(req, timeout=60).read())
            except urllib.error.HTTPError as e:
                if e.code == 401 and not signed_in_again:
                    self.c = sign_in(self.c)
                    signed_in_again = True
                    continue
                if e.code < 500 or attempt == retries:
                    raise RuntimeError(f"Sense {e.code} on {path.split('?')[0]}") from None
            except (urllib.error.URLError, TimeoutError):
                if attempt == retries:
                    raise
            time.sleep(3 * (attempt + 1))

    def feed(self):
        """(url, headers) for the live websocket feed. Don't print the url."""
        url = (f"wss://clientrt.sense.com/monitors/{self.monitor_id}/realtimefeed"
               f"?access_token={self.c['access_token']}")
        return url, {"x-sense-device-id": self.c["device_id"]}

    def refresh(self):
        self.c = sign_in(self.c)
