"""Unit tests for traffic.py: frame parsing, the broadcast checks, repeater
handling and the pcap reader. Synthetic frames and made-up MACs only."""
import io
import os
import socket
import struct
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import isolated  # noqa: E402,F401  (first: keeps the tests off live data)
import traffic  # noqa: E402

ME = "02:00:00:00:00:01"
A = "02:00:00:00:00:0A"
B = "02:00:00:00:00:0B"
RPT = "02:00:00:00:00:EE"           # a repeater
GW = "02:00:00:00:00:FE"
BC = "FF:FF:FF:FF:FF:FF"
MDNS4 = "01:00:5E:00:00:FB"


def mac(s):
    return bytes(int(x, 16) for x in s.split(":"))


def eth(dst, src, et, payload):
    return mac(dst) + mac(src) + struct.pack("!H", et) + payload


def arp(src, op, spa, tpa, sha=None):
    body = struct.pack("!HHBBH", 1, 0x0800, 6, 4, op) + mac(sha or src) + \
        socket.inet_aton(spa) + b"\x00" * 6 + socket.inet_aton(tpa)
    return eth(BC, src, 0x0806, body)


def udp4(dst, src, ipsrc, ipdst, sport, dport, data=b"x" * 20):
    udp = struct.pack("!HHHH", sport, dport, 8 + len(data), 0) + data
    ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), 0, 0, 64, 17, 0,
                     socket.inet_aton(ipsrc), socket.inet_aton(ipdst))
    return eth(dst, src, 0x0800, ip + udp)


def dhcp(src, server_ip, client, msgtype, router="192.168.1.1"):
    bootp = bytes([2, 1, 6, 0]) + b"\x00" * 24 + mac(client) + b"\x00" * 202
    opts = bytes([53, 1, msgtype, 54, 4]) + socket.inet_aton(server_ip) + \
        bytes([3, 4]) + socket.inet_aton(router) + b"\xff"
    return udp4(BC, src, server_ip, "255.255.255.255", 67, 68,
                bootp + b"\x63\x82\x53\x63" + opts)


def ll6(m):
    """The EUI-64 link-local address of a MAC."""
    b = mac(m)
    return socket.inet_ntop(socket.AF_INET6, b"\xfe\x80" + b"\x00" * 6 +
                            bytes([b[0] ^ 2, b[1], b[2], 0xFF, 0xFE, b[3], b[4], b[5]]))


def ra(src, ip6src, lifetime):
    icmp = struct.pack("!BBHBBH", 134, 0, 0, 64, 0, lifetime) + b"\x00" * 8
    hdr = struct.pack("!IHBB", 0x60000000, len(icmp), 58, 255) + \
        socket.inet_pton(socket.AF_INET6, ip6src) + socket.inet_pton(socket.AF_INET6, "ff02::1")
    return eth("33:33:00:00:00:01", src, 0x86DD, hdr + icmp)


def mdns6(dst, src, ip6src):
    udp = struct.pack("!HHHH", 5353, 5353, 28, 0) + b"q" * 20
    hdr = struct.pack("!IHBB", 0x60000000, len(udp), 17, 255) + \
        socket.inet_pton(socket.AF_INET6, ip6src) + socket.inet_pton(socket.AF_INET6, "ff02::fb")
    return eth(dst, src, 0x86DD, hdr + udp)


def run(frames, **kw):
    """frames: list of bytes (1 s apart unless (ts, bytes) tuples)."""
    seq = [(f if isinstance(f, tuple) else (float(i), f)) for i, f in enumerate(frames)]
    return traffic.analyze(seq, my_mac=ME, subnet="192.168.1.0/24", **kw)


def kinds(stats):
    return [i["kind"] for i in stats["issues"]]


class TestParse(unittest.TestCase):
    def test_services(self):
        self.assertEqual(traffic.parse(arp(A, 1, "192.168.1.10", "192.168.1.1"))["service"], "ARP")
        p = traffic.parse(udp4(MDNS4, A, "192.168.1.10", "224.0.0.251", 5353, 5353))
        self.assertEqual((p["service"], p["cast"]), ("mDNS", "multicast"))
        p = traffic.parse(udp4(BC, A, "192.168.1.10", "255.255.255.255", 50000, 1900))
        self.assertEqual((p["service"], p["cast"]), ("SSDP/UPnP", "broadcast"))
        p = traffic.parse(dhcp(GW, "192.168.1.1", A, 2))
        self.assertEqual((p["dhcp_type"], p["dhcp_server"], p["dhcp_chaddr"]),
                         ("OFFER", "192.168.1.1", A))
        p = traffic.parse(ra(GW, ll6(GW), 1800))
        self.assertEqual((p["service"], p["ra_lifetime"]), ("IPv6 router advertisement", 1800))
        stp = mac("01:80:C2:00:00:00") + mac(A) + struct.pack("!H", 38) + b"\x42" * 38
        self.assertTrue(traffic.parse(stp)["service"].startswith("STP"))

    def test_odd_frames_do_not_raise(self):
        for f in (b"", b"\x00" * 13, eth(BC, A, 0x0800, b"\x45"), eth(BC, A, 0x86DD, b"")):
            traffic.parse(f)
        # every truncation of real frames (inet_ntoa raises OSError on short input)
        for full in (dhcp(GW, "192.168.1.1", A, 2), arp(A, 1, "192.168.1.10", "192.168.1.1"),
                     ra(GW, ll6(GW), 1800)):
            for cut in range(len(full)):
                traffic.parse(full[:cut])
        # a DHCP option claiming 4 bytes with only 2 left
        bad = dhcp(GW, "192.168.1.1", A, 2)
        i = bad.index(bytes([54, 4]))
        traffic.parse(bad[:i + 4])
        run([bad[:i + 4], b"\xff" * 20])

    def test_eui64(self):
        self.assertEqual(traffic.eui64_mac(ll6(A)), A)
        self.assertEqual(traffic.eui64_mac("fe80::1c5c:59bb:2d7f:4dbb"), "")
        self.assertEqual(traffic.eui64_mac("192.168.1.1"), "")


class TestChecks(unittest.TestCase):
    def test_clean_network_has_no_issues(self):
        s = run([arp(A, 1, "192.168.1.10", "192.168.1.1"),
                 udp4(MDNS4, B, "192.168.1.11", "224.0.0.251", 5353, 5353),
                 dhcp(GW, "192.168.1.1", A, 5)])
        self.assertEqual(s["issues"], [])
        self.assertEqual(s["totals"]["broadcast"]["frames"], 2)

    def test_multicast_converted_to_unicast_counts_as_multicast(self):
        s = run([udp4(ME, A, "192.168.1.10", "224.0.0.251", 5353, 5353)])
        self.assertEqual(s["totals"]["multicast"]["frames"], 1)
        self.assertEqual(s["totals"]["unicast-mine"]["frames"], 0)
        self.assertEqual(s["converted_to_unicast"], 1)

    def test_duplicate_ip(self):
        s = run([arp(A, 2, "192.168.1.50", "192.168.1.1"), arp(B, 2, "192.168.1.50", "192.168.1.1")])
        self.assertIn("duplicate-ip", kinds(s))

    def test_off_subnet_static_ip(self):
        s = run([arp(A, 1, "10.0.0.23", "10.0.0.1")])
        self.assertIn("off-subnet", kinds(s))

    def test_rogue_dhcp(self):
        s = run([dhcp(GW, "192.168.1.1", A, 2), dhcp(B, "192.168.0.1", A, 2, "192.168.0.1")])
        self.assertEqual(s["issues"][0]["kind"], "rogue-dhcp")
        self.assertEqual(s["issues"][0]["severity"], "high")

    def test_dhcp_failing(self):
        disc = udp4(BC, A, "0.0.0.0", "255.255.255.255", 68, 67,
                    bytes([1, 1, 6, 0]) + b"\x00" * 24 + mac(A) + b"\x00" * 202
                    + b"\x63\x82\x53\x63" + bytes([53, 1, 1, 255]))
        self.assertIn("dhcp-failing", kinds(run([disc] * 4)))
        self.assertNotIn("dhcp-failing", kinds(run([disc] * 4 + [dhcp(GW, "192.168.1.1", A, 2)])))

    def test_link_local_with_and_without_a_lease(self):
        ll = udp4(BC, A, "169.254.9.9", "255.255.255.255", 5000, 5000)
        self.assertEqual(run([ll])["issues"][0]["severity"], "medium")
        both = run([ll, udp4(BC, A, "192.168.1.10", "255.255.255.255", 5000, 5000)])
        self.assertEqual(both["issues"][0]["severity"], "info")
        refined = traffic.refine(run([ll]), {A: "192.168.1.10"})
        self.assertEqual(refined["issues"][0]["severity"], "info")

    def test_router_advertisements(self):
        self.assertIn("multiple-ra", kinds(run([ra(GW, ll6(GW), 1800), ra(B, ll6(B), 1800)])))
        # lifetime 0 = "not a default router"
        self.assertNotIn("multiple-ra", kinds(run([ra(GW, ll6(GW), 1800), ra(B, ll6(B), 0)])))
        # a repeater re-sending the gateway's RA is still one router
        self.assertNotIn("multiple-ra", kinds(run([ra(GW, ll6(GW), 1800), ra(RPT, ll6(GW), 1800)])))

    def test_chatty_mdns(self):
        frames = [(i * 0.1, udp4(MDNS4, A, "192.168.1.10", "224.0.0.251", 5353, 5353,
                                 bytes([i % 256]) * 20)) for i in range(600)]   # 600/min
        self.assertIn("chatty", kinds(run(frames)))
        calm = [(i * 0.5, f) for i, (_, f) in enumerate(frames[:240])]           # 120/min
        self.assertNotIn("chatty", kinds(run(calm)))

    def test_legacy_name_broadcasts(self):
        s = run([udp4(BC, A, "192.168.1.10", "192.168.1.255", 137, 137)])
        self.assertIn("legacy-name", kinds(s))
        self.assertIn(A, s["issues"][0]["detail"])

    def test_unicast_flood(self):
        f = [udp4(B, A, "192.168.1.10", "192.168.1.11", 40000, 443, bytes([i % 256]) * 40)
             for i in range(80)]
        self.assertIn("unicast-flood", kinds(run(f)))


class TestRepeater(unittest.TestCase):
    def test_repeated_packets_are_credited_once(self):
        frames, t = [], 0.0
        for src in (A, B):
            for i in range(5):
                f = mdns6("33:33:00:00:00:FB", src, ll6(src))[:-1] + bytes([i])
                frames.append((t, f))                         # direct
                frames.append((t + 0.01, mac("33:33:00:00:00:FB") + mac(RPT) + f[12:]))
                t += 2
        s = run(frames)
        self.assertEqual(s["senders"][A]["multicast"], 5)
        self.assertEqual(s["senders"][A]["via"], [])           # heard directly too
        self.assertEqual(s["senders"][RPT]["repeated"], 10)
        self.assertEqual(s["senders"][RPT]["multicast"], 0)
        self.assertEqual(list(s["repeaters"]), [RPT])
        self.assertIn("repeater", kinds(s))

    def test_device_only_heard_through_repeater(self):
        frames = [(float(i), mac("33:33:00:00:00:FB") + mac(RPT) +
                   mdns6("33:33:00:00:00:FB", A, ll6(A))[12:]) for i in range(3)]
        frames += [(10.0 + i, mac("33:33:00:00:00:FB") + mac(RPT) +
                    mdns6("33:33:00:00:00:FB", B, ll6(B))[12:]) for i in range(3)]
        s = run(frames)
        self.assertEqual(s["senders"][A]["via"], [RPT])
        self.assertEqual(s["senders"][A]["multicast"], 3)

    def test_access_point_converted_copies_are_not_a_repeater(self):
        """This machine's AP sends each multicast as multicast and again as unicast
        to us, sometimes under its own MAC: count once, call it the AP."""
        frames, t = [], 0.0
        for src in (A, B):
            for i in range(10):
                f = mdns6("33:33:00:00:00:FB", src, ll6(src))[:-1] + bytes([i])
                frames.append((t, f))                                    # multicast
                frames.append((t + 0.01, mac(ME) + mac(RPT) + f[12:]))  # AP's copy to us
                t += 2
        s = run(frames)
        self.assertEqual(s["senders"][A]["multicast"], 10)
        self.assertEqual(s["access_points"], [RPT])
        self.assertEqual(s["repeaters"], {})
        self.assertIn("ap-double-delivery", kinds(s))
        self.assertNotIn("repeater", kinds(s))
        self.assertEqual(s["duplicates"]["frames"], 20)

    def test_same_device_multicast_and_converted_copy_count_once(self):
        frames = []
        for i in range(20):
            f = udp4(MDNS4, A, "192.168.1.10", "224.0.0.251", 5353, 5353, bytes([i]) * 20)
            frames += [(i * 2.0, f), (i * 2.0 + 0.05, mac(ME) + f[6:])]   # converted copy
        s = run(frames)
        self.assertEqual(s["senders"][A]["multicast"], 20)
        self.assertEqual(s["duplicates"]["twice"], 20)
        self.assertIn("ap-double-delivery", kinds(s))

    def test_a_device_repeating_itself_still_counts(self):
        f = udp4(MDNS4, A, "192.168.1.10", "224.0.0.251", 5353, 5353)
        s = run([(0.0, f), (0.25, f), (0.5, f)])                  # mDNS probes
        self.assertEqual(s["senders"][A]["multicast"], 3)
        self.assertEqual(s["duplicates"]["frames"], 0)

    def test_repeater_arp_for_others_is_not_a_conflict(self):
        frames, t = [], 0.0
        for src in (A, B):
            f = mdns6("33:33:00:00:00:FB", src, ll6(src))
            frames += [(t, f), (t + 0.01, mac("33:33:00:00:00:FB") + mac(RPT) + f[12:])]
            t += 2
        frames += [(t, arp(A, 2, "192.168.1.10", "192.168.1.1")),
                   (t + 1, arp(RPT, 2, "192.168.1.10", "192.168.1.1"))]
        self.assertNotIn("duplicate-ip", kinds(run(frames)))


class TestPcapAndRender(unittest.TestCase):
    def pcap(self, frames):
        out = io.BytesIO()
        out.write(struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1))
        for i, f in enumerate(frames):
            out.write(struct.pack("<IIII", 1700000000 + i, 0, len(f), len(f)) + f)
        return out.getvalue()

    def test_read_pcap_roundtrip(self):
        frames = [arp(A, 1, "192.168.1.10", "192.168.1.1"), dhcp(GW, "192.168.1.1", A, 5)]
        got = list(traffic.read_pcap(io.BytesIO(self.pcap(frames))))
        self.assertEqual([f for _, f in got], frames)
        self.assertEqual(got[1][0] - got[0][0], 1.0)
        with self.assertRaises(ValueError):
            list(traffic.read_pcap(io.BytesIO(b"\x0a\x0d\x0d\x0a" + b"\x00" * 20)))

    def test_render_names_devices(self):
        s = run([arp(A, 1, "10.0.0.23", "10.0.0.1"),
                 udp4(MDNS4, B, "192.168.1.11", "224.0.0.251", 5353, 5353)])
        text = traffic.render(s, {A: "Old Printer"})
        for want in ("1. Services by bandwidth", "2. Top broadcast", "3. Issues",
                     "Old Printer (" + A + ")", "mDNS"):
            self.assertIn(want, text)

    def test_cli_on_a_pcap(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "cap.pcap")
            with open(path, "wb") as f:
                f.write(self.pcap([arp(A, 2, "192.168.1.50", "192.168.1.1"),
                                   arp(B, 2, "192.168.1.50", "192.168.1.1")]))
            env = dict(os.environ, NETINV_HOME=d, NETINV_CONFIG=os.path.join(d, "none"))
            r = subprocess.run([sys.executable, os.path.join(HERE, "netinv.py"), "traffic",
                                "--pcap", path], capture_output=True, text=True, env=env,
                               timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("Two devices claim 192.168.1.50", r.stdout)
            self.assertTrue(os.path.exists(os.path.join(d, "traffic.json")))


class TestByDeviceAndView(unittest.TestCase):
    def stats(self):
        # A: off-subnet (medium) + legacy NetBIOS (low); B: legacy only
        return run([arp(A, 1, "10.0.0.23", "10.0.0.1"),
                    udp4(BC, A, "192.168.1.10", "192.168.1.255", 137, 137),
                    udp4(BC, B, "192.168.1.11", "192.168.1.255", 137, 137)])

    def test_rollup_worst_first(self):
        devs = traffic.by_device(self.stats())
        self.assertEqual([d["mac"] for d in devs], [A, B])
        self.assertEqual(devs[0]["worst"], "medium")
        self.assertEqual([i["kind"] for i in devs[0]["issues"]], ["off-subnet", "legacy-name"])

    def test_render_lists_devices_to_look_at(self):
        text = traffic.render(self.stats(), {A: "Old Printer"})
        part = text.split("4. Devices to look at")[1]
        self.assertIn("[MEDIUM] Old Printer", part)
        self.assertIn("Legacy Windows name broadcasts", part)

    def test_view_names_devices_and_rates(self):
        v = traffic.view(self.stats(), {A: "Old Printer"}, {A: "192.168.1.10"})
        self.assertEqual(v["devices"][0]["name"], "Old Printer")
        self.assertEqual(v["devices"][0]["ip"], "192.168.1.10")
        self.assertIn("Old Printer (" + A + ")", v["issues"][0]["detail"])
        self.assertEqual(v["group_services"][0]["service"], "NetBIOS-NS")
        self.assertTrue(all("kbps" in t for t in v["totals"].values()))

    def test_view_of_an_old_file_does_not_raise(self):
        traffic.view({"seconds": 10, "issues": []})


import json  # noqa: E402
from unittest import mock  # noqa: E402

import netinv  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_battery  # noqa: E402  (its server harness; module import keeps its tests out)


class TestTrafficServer(test_battery._ServerCase):
    def start(self, via="", stats=None, **kw):
        super().start(**kw)
        d = self.tmp.name
        extra = {"TRAFFIC_JSON": os.path.join(d, "traffic.json"),
                 "TRAFFIC_LOCK": os.path.join(d, ".traffic.running"),
                 "MASTER": os.path.join(d, "devices.csv"), "TRAFFIC_VIA": via}
        for k, v in extra.items():
            p = mock.patch.object(netinv, k, v)
            p.start()
            self.patches.append(p)
        with open(extra["MASTER"], "w") as f:
            f.write(";".join(netinv.FIELDS) + "\n")
            f.write(f"Old Printer;{A};192.168.1.10;;;;online;;;;;;\n")
        if stats is not None:
            with open(extra["TRAFFIC_JSON"], "w") as f:
                json.dump(stats, f)

    def api(self):
        return json.loads(self.get("/api/traffic"))

    def test_page_and_empty_api(self):
        self.start()
        page = self.get("/traffic")
        self.assertIn("<h1>Traffic</h1>", page)
        self.assertNotIn("__WRITABLE__", page)
        self.assertIn('href="traffic"', self.get("/"))
        j = self.api()
        self.assertIsNone(j["captured_at"])
        self.assertFalse(j["can_run"])

    def test_api_names_the_devices(self):
        self.start(stats=run([arp(A, 1, "10.0.0.23", "10.0.0.1")]))
        j = self.api()
        self.assertEqual(j["devices"][0]["name"], "Old Printer")
        self.assertEqual(j["issues"][0]["kind"], "off-subnet")
        self.assertIn("last_run", j)

    def test_run_now_gates(self):
        self.start(allow_write=False, via="pi@host")
        self.assertEqual(self.post("/api/traffic-run", {})[0], 403)

    def test_run_now_needs_somewhere_to_capture(self):
        self.start()
        with mock.patch.object(netinv.os, "geteuid", return_value=501):
            code, j = self.post("/api/traffic-run", {})
        self.assertEqual(code, 409)
        self.assertIn("traffic_via", j["error"])

    def test_run_now_starts_a_capture(self):
        self.start(via="pi@host")
        done = []
        with mock.patch.object(netinv, "run_traffic", side_effect=lambda s, **k: done.append(s)):
            code, j = self.post("/api/traffic-run", {"seconds": 5})
            for _ in range(50):
                if done:
                    break
                __import__("time").sleep(0.05)
        self.assertEqual(code, 202)
        self.assertEqual(done, [30])                # clamped to 30..600 s

    def test_run_now_refuses_while_running(self):
        self.start(via="pi@host")
        with open(netinv.TRAFFIC_LOCK, "w") as f:
            json.dump({"started": "now", "seconds": 120, "via": "pi@host"}, f)
        self.assertEqual(self.post("/api/traffic-run", {})[0], 409)
        self.assertEqual(self.api()["running"]["via"], "host")              # no ssh user for viewers

    def test_other_devices_cannot_run_it(self):
        self.start(via="pi@host", local=False)
        self.assertEqual(self.post("/api/traffic-run", {})[0], 403)


class TestRunTrafficLock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.patches = [mock.patch.object(netinv, k, v) for k, v in {
            "TRAFFIC_JSON": os.path.join(d, "traffic.json"),
            "TRAFFIC_LOCK": os.path.join(d, ".traffic.running"),
            "MASTER": os.path.join(d, "devices.csv")}.items()]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_fresh_lock_blocks_and_stale_lock_is_ignored(self):
        with open(netinv.TRAFFIC_LOCK, "w") as f:
            json.dump({"seconds": 120}, f)
        with self.assertRaises(netinv.TrafficError):
            netinv.run_traffic(120, via="pi@host")
        old = __import__("time").time() - 3600
        os.utime(netinv.TRAFFIC_LOCK, (old, old))
        self.assertIsNone(netinv.traffic_running())
        fake = mock.Mock(returncode=0, stdout=json.dumps(run([arp(A, 1, "10.0.0.23",
                                                                  "10.0.0.1")])).encode())
        with mock.patch.object(netinv.subprocess, "run", return_value=fake):
            stats = netinv.run_traffic(60, via="pi@host", say=lambda m: None)
        self.assertEqual(stats["via"], "pi@host")
        self.assertFalse(os.path.exists(netinv.TRAFFIC_LOCK))      # released
        self.assertTrue(os.path.exists(netinv.TRAFFIC_JSON))

    def test_failed_capture_releases_the_lock(self):
        fake = mock.Mock(returncode=1, stderr=b"sudo: a password is required", stdout=b"")
        with mock.patch.object(netinv.subprocess, "run", return_value=fake):
            with self.assertRaises(netinv.TrafficError) as e:
                netinv.run_traffic(60, via="pi@host", say=lambda m: None)
        self.assertIn("password is required", str(e.exception))
        self.assertFalse(os.path.exists(netinv.TRAFFIC_LOCK))

    def test_export_site_includes_the_page(self):
        out = os.path.join(self.tmp.name, "site")
        with mock.patch.object(netinv, "api_payload", return_value={}):
            files = netinv.export_site(out)
        self.assertIn("traffic/index.html", files)
        self.assertIn("api/traffic", files)
        page = open(os.path.join(out, "traffic/index.html")).read()
        self.assertIn('<base href="../">', page)
        self.assertNotIn("setInterval(load", page)


def dhcp_client(client, msgtype, requested=None):
    """A client's DHCP broadcast from 0.0.0.0 (DISCOVER=1, REQUEST=3)."""
    bootp = bytes([1, 1, 6, 0]) + b"\x00" * 24 + mac(client) + b"\x00" * 202
    opts = bytes([53, 1, msgtype])
    if requested:
        opts += bytes([50, 4]) + socket.inet_aton(requested)
    return udp4(BC, client, "0.0.0.0", "255.255.255.255", 68, 67,
                bootp + b"\x63\x82\x53\x63" + opts + b"\xff")


class TestJoins(unittest.TestCase):
    def test_dhcp_request_names_the_client_and_its_address(self):
        self.assertEqual(traffic.heard(dhcp_client(A, 3, "192.168.1.20")),
                         (A, "192.168.1.20", "dhcp"))

    def test_dhcp_discover_without_an_address(self):
        self.assertEqual(traffic.heard(dhcp_client(A, 1)), (A, "", "dhcp"))

    def test_arp_sender(self):
        self.assertEqual(traffic.heard(arp(A, 1, "192.168.1.10", "192.168.1.1")),
                         (A, "192.168.1.10", "arp"))

    def test_arp_probe_has_no_address(self):
        self.assertEqual(traffic.heard(arp(A, 1, "0.0.0.0", "192.168.1.10")), (A, "", "arp"))

    def test_server_replies_and_other_traffic_are_not_joins(self):
        self.assertIsNone(traffic.heard(dhcp(GW, "192.168.1.1", A, 2)))      # OFFER
        self.assertIsNone(traffic.heard(udp4(BC, A, "192.168.1.10", "255.255.255.255",
                                             5000, 5001)))
        self.assertIsNone(traffic.heard(mdns6("33:33:00:00:00:FB", A, ll6(A))))
        self.assertIsNone(traffic.heard(b"\x00" * 10))

    def test_truncated_arp_does_not_raise(self):
        self.assertIsNone(traffic.heard(arp(A, 1, "192.168.1.10", "192.168.1.1")[:20]))

    def test_listen_prints_a_line_per_device_and_quiets_arp_repeats(self):
        out = io.StringIO()
        frames = [(0.0, arp(A, 1, "192.168.1.10", "192.168.1.1")),
                  (5.0, arp(A, 1, "192.168.1.10", "192.168.1.1")),     # repeat: quiet
                  (6.0, dhcp_client(B, 3, "192.168.1.11")),
                  (7.0, dhcp_client(B, 3, "192.168.1.11")),            # DHCP always
                  (90.0, arp(A, 1, "192.168.1.10", "192.168.1.1"))]
        traffic.listen(frames, out=out)
        lines = [json.loads(l) for l in out.getvalue().splitlines()]
        self.assertEqual([(l["mac"], l["how"]) for l in lines],
                         [(A, "arp"), (B, "dhcp"), (B, "dhcp"), (A, "arp")])


if __name__ == "__main__":
    unittest.main()
