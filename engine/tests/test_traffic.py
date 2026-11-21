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


if __name__ == "__main__":
    unittest.main()
