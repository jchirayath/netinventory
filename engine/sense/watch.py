"""Watch Sense's live feed and log power steps and device on/off changes.

    python3 watch.py [minutes]      # default 30

Prints, and appends to data/live/YYYY-MM-DD.log:
  STEP   total house power moved by >= 150 W and held for about 3 seconds
  ON/OFF a Sense device appeared in or left the live device list
  level  once a minute: total watts and the six biggest live devices

Use it while switching an appliance on and off by hand: the STEP shows what
the appliance draws, and ON/OFF shows which Sense device (if any) is it.
"""
import asyncio
import datetime as dt
import json
import statistics
import sys
import time

import aiohttp

from sense_api import Sense, data_dir

STEP_W, STEADY_W, WINDOW = 150, 120, 6  # ~2 readings a second


def main():
    minutes = float(sys.argv[1]) if len(sys.argv) > 1 else 30
    log = open(data_dir("live") / f"{dt.date.today().isoformat()}.log", "a", buffering=1)

    def say(*parts):
        line = " ".join(str(p) for p in (dt.datetime.now().strftime("%H:%M:%S"),) + parts)
        print(line, flush=True)
        log.write(line + "\n")

    s = Sense()
    say(f"watch start, {minutes:g} min")
    asyncio.run(watch(s, time.time() + minutes * 60, say))
    say("watch done")


async def watch(s, end, say):
    buf, level, prev, last_level = [], None, {}, 0
    while time.time() < end:
        url, headers = s.feed()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(url, headers=headers, heartbeat=20) as ws:
                    async for m in ws:
                        d = json.loads(m.data)
                        if d.get("type") != "realtime_update":
                            continue
                        p = d["payload"]
                        devs = {x["name"]: round(x["w"]) for x in p.get("devices", [])}
                        buf = (buf + [p["w"]])[-WINDOW:]
                        if len(buf) == WINDOW:
                            med = statistics.median(buf)
                            if level is None:
                                level = med
                                say("start", round(med), "W")
                            elif abs(med - level) >= STEP_W and max(buf) - min(buf) < STEADY_W:
                                say(f"STEP {round(med - level):+} W -> {round(med)} W")
                                level = med
                        for n in sorted(set(devs) - set(prev)):
                            say("ON ", n, devs[n], "W")
                        for n in sorted(set(prev) - set(devs)):
                            say("OFF", n)
                        prev = devs
                        if time.time() - last_level > 60:
                            top = sorted(devs.items(), key=lambda kv: -kv[1])[:6]
                            say("level", round(p["w"]), "W |", ", ".join(f"{n} {w}" for n, w in top))
                            last_level = time.time()
                        if time.time() > end:
                            break
        except aiohttp.WSServerHandshakeError as e:
            say(f"feed refused ({e.status}); signing in again")
            s.refresh()
            await asyncio.sleep(3)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            say("feed error", type(e).__name__)
            await asyncio.sleep(3)


if __name__ == "__main__":
    main()
