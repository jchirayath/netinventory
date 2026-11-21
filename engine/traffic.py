#!/usr/bin/env python3
"""
traffic - what is on the wire: which services use the bandwidth, who sends the
most broadcasts, and what in the broadcast traffic looks misconfigured.

Stdlib only, so the same file runs on the Mac, on the Pi, and piped over ssh
(`ssh pi sudo python3 - --capture wlan0 120 < traffic.py`).

What one machine can see on a switched / Wi-Fi network:
  * every broadcast and multicast frame in the LAN (ARP, DHCP, mDNS, SSDP, ...)
    from every device - so broadcast questions are answered network-wide;
  * unicast only to and from itself. Bandwidth between two other devices (a TV
    streaming from the internet) never reaches it; the gateway would have to
    report that. Unicast for someone else showing up here is itself a finding
    (the switch is flooding).

Sources: a live Linux raw socket (root or CAP_NET_RAW), `tcpdump -w -` on
macOS (root), or a pcap file. The analysis is pure: frames in, a JSON-able
dict out (keyed by MAC/IP; names are applied when rendering).
"""

import ipaddress
import json
import os
import re
import socket
import struct
import subprocess
import sys
import time
from collections import defaultdict

BCAST = b"\xff" * 6

# Well-known service labels. Discovery/broadcast protocols first, then the
# unicast services a home machine typically talks.
UDP_PORTS = {
    53: "DNS", 67: "DHCP", 68: "DHCP", 69: "TFTP", 123: "NTP", 137: "NetBIOS-NS",
    138: "NetBIOS-DGM", 161: "SNMP", 427: "SLP", 443: "QUIC", 500: "IPsec",
    546: "DHCPv6", 547: "DHCPv6", 1900: "SSDP/UPnP", 1982: "Yeelight discovery",
    3289: "Epson printer discovery", 3478: "STUN", 3702: "WS-Discovery",
    4500: "IPsec-NAT", 5350: "NAT-PMP", 5351: "NAT-PMP", 5353: "mDNS",
    5355: "LLMNR", 5683: "CoAP", 6666: "Tuya discovery", 6667: "Tuya discovery",
    7000: "AirPlay", 9999: "TP-Link Kasa discovery", 10001: "Ubiquiti discovery",
    17500: "Dropbox LAN sync", 20002: "TP-Link discovery", 21027: "Syncthing discovery",
    32412: "Plex GDM", 32414: "Plex GDM", 32410: "Plex GDM", 50000: "Wyze discovery",
    56700: "LIFX", 57621: "Spotify Connect", 1124: "HP printer discovery",
    8612: "Canon printer discovery", 15600: "Hue discovery", 6970: "Chromecast",
    10101: "Google Cast",
}
TCP_PORTS = {
    21: "FTP", 22: "SSH", 23: "Telnet", 25: "SMTP", 53: "DNS", 80: "HTTP",
    110: "POP3", 139: "SMB", 143: "IMAP", 443: "HTTPS", 445: "SMB", 465: "SMTP",
    548: "AFP", 554: "RTSP", 587: "SMTP", 631: "IPP printing", 853: "DNS-over-TLS",
    993: "IMAP", 1883: "MQTT", 3000: "HTTP-alt", 3389: "RDP", 5000: "AirPlay/UPnP",
    5223: "Apple push", 5228: "Google push", 5900: "VNC", 7000: "AirPlay",
    8008: "Google Cast", 8009: "Google Cast", 8080: "HTTP-alt", 8443: "HTTPS-alt",
    8787: "netinv dashboard", 8883: "MQTT-TLS", 9100: "Printing", 62078: "Apple sync",
    8123: "Home Assistant", 9999: "TP-Link Kasa control", 6466: "Android TV remote",
    6467: "Android TV remote", 6668: "Tuya local control", 1400: "Sonos",
    8060: "Roku control", 8001: "Samsung TV control", 8002: "Samsung TV control",
    55443: "Yeelight control", 4070: "Spotify Connect", 32400: "Plex",
    49152: "UPnP control", 49153: "UPnP control", 49154: "UPnP control",
}
ETHERTYPES = {
    0x0806: "ARP", 0x0842: "Wake-on-LAN", 0x888E: "EAPOL (Wi-Fi auth)",
    0x88CC: "LLDP", 0x88E1: "HomePlug powerline", 0x8912: "HomePlug powerline",
    0x893A: "IEEE 1905 (mesh)", 0x8035: "RARP", 0x88A8: "802.1ad",
    0x8899: "Realtek RRCP", 0x88B5: "Local experimental", 0x22F0: "AVB",
}
ICMP6 = {128: "ICMPv6 echo", 129: "ICMPv6 echo", 130: "MLD", 131: "MLD", 132: "MLD",
         143: "MLD", 133: "IPv6 router solicitation", 134: "IPv6 router advertisement",
         135: "IPv6 neighbor discovery", 136: "IPv6 neighbor discovery", 137: "IPv6 redirect"}
# Discovery chatter we rate-check per sender (frames per minute that is a lot).
# Normal is a few a minute; Rokus and Hue bridges run ~150 mDNS/min, which is
# chatty but harmless, so the bar sits well above that.
CHATTY = {"mDNS": 300, "SSDP/UPnP": 120, "LLMNR": 60, "NetBIOS-NS": 60,
          "WS-Discovery": 60, "Tuya discovery": 60, "TP-Link Kasa discovery": 60}
LINKLOCAL_OK = ("Harmless for most devices (set-top boxes and printers often keep one "
                "for local discovery).")
DHCP_TYPES = {1: "DISCOVER", 2: "OFFER", 3: "REQUEST", 4: "DECLINE", 5: "ACK",
              6: "NAK", 7: "RELEASE", 8: "INFORM"}


def mac_str(b):
    return ":".join(f"{x:02X}" for x in b)


def is_private_mac(mac):
    """Locally administered (randomized) MAC: second hex digit is 2, 6, A or E."""
    try:
        return bool(int(mac[1], 16) & 2)
    except (ValueError, IndexError):
        return False


def _port_service(table, proto, sport, dport):
    for p in (dport, sport):
        if p in table:
            return table[p]
    return f"{proto}/{min(sport, dport)}"


# --------------------------------------------------------------------------- #
# frame parsing
# --------------------------------------------------------------------------- #
def parse(frame):
    """One Ethernet frame -> dict (src, dst, cast, service, len, and the fields
    the checks need). Never raises on a short or odd frame."""
    p = {"len": len(frame), "service": "other"}
    if len(frame) < 14:
        p.update(src="", dst="", cast="unicast", service="runt")
        return p
    dst, src = frame[0:6], frame[6:12]
    p["dst"], p["src"] = mac_str(dst), mac_str(src)
    p["cast"] = "broadcast" if dst == BCAST else "multicast" if dst[0] & 1 else "unicast"
    et, off = struct.unpack("!H", frame[12:14])[0], 14
    if et in (0x8100, 0x88A8) and len(frame) >= 18:
        p["vlan"] = struct.unpack("!H", frame[14:16])[0] & 0x0FFF
        et, off = struct.unpack("!H", frame[16:18])[0], 18
    p["ethertype"] = et
    try:
        if et < 0x0600:                       # 802.3 length + LLC
            if p["dst"] in ("01:80:C2:00:00:00", "01:00:0C:CC:CC:CD"):
                p["service"] = "STP (switch loop protection)"
            elif p["dst"] == "01:00:0C:CC:CC:CC":
                p["service"] = "CDP"
            else:
                p["service"] = "802.3/LLC"
        elif et == 0x0800:
            _ipv4(frame, off, p)
        elif et == 0x86DD:
            _ipv6(frame, off, p)
        elif et == 0x0806:
            _arp(frame, off, p)
        else:
            p["service"] = ETHERTYPES.get(et, f"ethertype 0x{et:04X}")
    except (struct.error, IndexError, ValueError, OSError):
        pass                                  # truncated/odd frame: keep what parsed
    return p


def _arp(f, off, p):
    p["service"] = "ARP"
    op = struct.unpack("!H", f[off + 6:off + 8])[0]
    p["arp_op"] = op
    p["arp_sha"] = mac_str(f[off + 8:off + 14])
    p["arp_spa"] = socket.inet_ntoa(f[off + 14:off + 18])
    p["arp_tpa"] = socket.inet_ntoa(f[off + 24:off + 28])


def _ipv4(f, off, p):
    ihl = (f[off] & 0x0F) * 4
    proto = f[off + 9]
    frag = struct.unpack("!H", f[off + 6:off + 8])[0] & 0x1FFF
    p["ip_src"] = socket.inet_ntoa(f[off + 12:off + 16])
    p["ip_dst"] = socket.inet_ntoa(f[off + 16:off + 20])
    l4 = off + ihl
    if proto == 2:
        p["service"] = "IGMP"
    elif proto == 1:
        p["service"] = "ICMP"
    elif proto in (6, 17) and frag == 0:
        sport, dport = struct.unpack("!HH", f[l4:l4 + 4])
        p["sport"], p["dport"] = sport, dport
        if proto == 17:
            p["service"] = _port_service(UDP_PORTS, "UDP", sport, dport)
            if p["service"] == "DHCP":
                _dhcp(f, l4 + 8, p)
        else:
            p["service"] = _port_service(TCP_PORTS, "TCP", sport, dport)
    else:
        p["service"] = f"IP proto {proto}"


def _dhcp(f, off, p):
    if f[off + 236:off + 240] != b"\x63\x82\x53\x63":
        return
    p["dhcp_chaddr"] = mac_str(f[off + 28:off + 34])
    i = off + 240
    while i < len(f) and f[i] != 255:
        if f[i] == 0:
            i += 1
            continue
        code, ln = f[i], f[i + 1]
        val = f[i + 2:i + 2 + ln]
        if code == 53 and ln >= 1:
            p["dhcp_type"] = DHCP_TYPES.get(val[0], str(val[0]))
        elif code == 54 and ln == 4:
            p["dhcp_server"] = socket.inet_ntoa(val)
        elif code == 3 and ln >= 4:
            p["dhcp_router"] = socket.inet_ntoa(val[:4])
        elif code == 50 and ln == 4:
            p["dhcp_requested"] = socket.inet_ntoa(val)
        i += 2 + ln


def _ipv6(f, off, p):
    nh = f[off + 6]
    p["ip_src"] = socket.inet_ntop(socket.AF_INET6, f[off + 8:off + 24])
    p["ip_dst"] = socket.inet_ntop(socket.AF_INET6, f[off + 24:off + 40])
    l4 = off + 40
    if nh == 0:                               # hop-by-hop (MLD rides on it)
        nh, l4 = f[l4], l4 + (f[l4 + 1] + 1) * 8
    if nh == 58:
        t = f[l4]
        p["icmp6_type"] = t
        p["service"] = ICMP6.get(t, "ICMPv6")
        if t == 134:                          # router lifetime 0 = "not a default router"
            p["ra_lifetime"] = struct.unpack("!H", f[l4 + 6:l4 + 8])[0]
    elif nh in (6, 17):
        sport, dport = struct.unpack("!HH", f[l4:l4 + 4])
        p["sport"], p["dport"] = sport, dport
        p["service"] = _port_service(UDP_PORTS if nh == 17 else TCP_PORTS,
                                     "UDP" if nh == 17 else "TCP", sport, dport)
    else:
        p["service"] = f"IPv6 next-header {nh}"


# --------------------------------------------------------------------------- #
# capture sources -> iterator of (timestamp, frame)
# --------------------------------------------------------------------------- #
def read_pcap(stream):
    """Classic pcap (what `tcpdump -w` writes), Ethernet link type only."""
    hdr = stream.read(24)
    if len(hdr) < 24:
        return
    magic = hdr[:4]
    if magic in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1"):
        e = "<"
    elif magic in (b"\xa1\xb2\xc3\xd4", b"\xa1\xb2\x3c\x4d"):
        e = ">"
    else:
        raise ValueError("not a pcap file (pcapng is not supported: "
                         "save with `tcpdump -w` or Wireshark's 'pcap' format)")
    nano = magic in (b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d")
    linktype = struct.unpack(e + "I", hdr[20:24])[0]
    if linktype != 1:
        raise ValueError(f"pcap link type {linktype} is not Ethernet")
    while True:
        rh = stream.read(16)
        if len(rh) < 16:
            return
        sec, frac, incl, _orig = struct.unpack(e + "IIII", rh)
        data = stream.read(incl)
        if len(data) < incl:
            return
        yield sec + frac / (1e9 if nano else 1e6), data


def live_linux(iface, seconds):
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0003))
    s.bind((iface, 0))
    s.settimeout(0.5)
    end = time.time() + seconds
    try:
        while time.time() < end:
            try:
                data = s.recv(65535)
            except socket.timeout:
                continue
            yield time.time(), data
    finally:
        s.close()


def live_tcpdump(iface, seconds, sudo=True):
    """macOS (or Linux with tcpdump): tcpdump writes pcap to a pipe."""
    cmd = ["tcpdump", "-i", iface, "-w", "-", "-U", "-s", "512", "-q"]
    if sudo and os.geteuid() != 0:
        cmd = ["sudo", "-n"] + cmd
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    killer = __import__("threading").Timer(seconds, proc.terminate)
    if seconds != float("inf"):          # --listen 0 runs until stopped
        killer.start()
    try:
        got = False
        for item in read_pcap(proc.stdout):
            got = True
            yield item
        if not got:
            err = proc.stderr.read().decode(errors="replace").strip()
            raise PermissionError(err or "tcpdump produced no data")
    finally:
        killer.cancel()
        proc.terminate()
        proc.wait()


def default_iface():
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/net/route") as f:
                for line in f.readlines()[1:]:
                    parts = line.split()
                    if parts[1] == "00000000":
                        return parts[0]
        except OSError:
            pass
        return "eth0"
    try:
        out = subprocess.run(["route", "-n", "get", "default"], capture_output=True,
                             text=True, timeout=5).stdout
        m = re.search(r"interface:\s*(\S+)", out)
        if m:
            return m.group(1)
    except (OSError, subprocess.SubprocessError):
        pass
    return "en0"


def iface_mac(iface):
    try:
        with open(f"/sys/class/net/{iface}/address") as f:
            return f.read().strip().upper()
    except OSError:
        pass
    try:
        out = subprocess.run(["ifconfig", iface], capture_output=True, text=True,
                             timeout=5).stdout
        m = re.search(r"ether\s+([0-9a-f:]{17})", out)
        return m.group(1).upper() if m else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def live(iface, seconds):
    if sys.platform.startswith("linux"):
        return live_linux(iface, seconds)
    return live_tcpdump(iface, seconds)


# --------------------------------------------------------------------------- #
# analysis
# --------------------------------------------------------------------------- #
def _new_sender():
    return {"frames": 0, "bytes": 0, "broadcast": 0, "multicast": 0,
            "services": defaultdict(int), "ips": set(),
            "repeated": 0,      # other devices' group frames this MAC re-sent
            "direct": 0,        # frames heard from this MAC itself
            "via": set()}       # repeaters that relayed it (kept only if never direct)


def eui64_mac(ip6):
    """The MAC inside an EUI-64 IPv6 address (fe80::da31:34ff:fecf:639c ->
    D8:31:34:CF:63:9C), or '' for IPv4 and privacy/random addresses."""
    if ":" not in (ip6 or ""):
        return ""
    try:
        b = ipaddress.IPv6Address(ip6).packed[8:]
    except ValueError:
        return ""
    if b[3] != 0xFF or b[4] != 0xFE:
        return ""
    return mac_str(bytes([b[0] ^ 2, b[1], b[2], b[5], b[6], b[7]]))


def analyze(frames, my_mac="", subnet="192.168.1.0/24", iface=""):
    """Aggregate frames into the stats + issues dict. frames: (ts, bytes)."""
    my_mac = (my_mac or "").upper()
    net = ipaddress.ip_network(subnet, strict=False)
    t0 = t1 = None
    totals = {c: {"frames": 0, "bytes": 0} for c in
              ("broadcast", "multicast", "unicast-mine", "unicast-other")}
    services = defaultdict(lambda: {"frames": 0, "bytes": 0, "bcast_frames": 0,
                                    "bcast_bytes": 0, "senders": set()})
    mine = defaultdict(lambda: {"frames": 0, "bytes": 0, "peers": set()})
    senders = defaultdict(_new_sender)
    arp_req = defaultdict(int)                 # sender MAC -> requests
    arp_targets = defaultdict(set)             # sender MAC -> distinct asked IPs
    arp_offnet = defaultdict(set)              # sender MAC -> off-subnet IPs involved
    ip_claims = defaultdict(set)               # IP -> MACs claiming it in ARP
    garp = defaultdict(int)
    linklocal = defaultdict(set)               # MAC -> 169.254 addresses used
    offnet_src = defaultdict(set)              # MAC -> off-subnet IPv4 sources in bcast
    dhcp_servers = defaultdict(lambda: {"macs": set(), "routers": set(), "msgs": 0})
    dhcp_discover = defaultdict(int)           # client MAC -> DISCOVERs
    dhcp_offered = set()                       # client MACs that got an OFFER/ACK
    dhcp_nak = defaultdict(int)
    ra_routers = defaultdict(lambda: {"macs": set(), "lifetime": 0})  # RA source IP
    ip4_macs = defaultdict(set)                # IPv4 source -> MACs credited with it
    mcast_groups = defaultdict(lambda: {"frames": 0, "bytes": 0, "senders": set()})
    other_unicast = defaultdict(lambda: {"frames": 0, "bytes": 0})
    vlans = set()
    stp = set()
    bcast_ip = str(net.broadcast_address)
    converted = 0
    # Wi-Fi repeaters (MAC translation) re-send other devices' broadcasts under
    # their own MAC. A group frame seen twice within a second from two MACs is
    # one packet repeated: count its airtime, credit it once.
    recent = {}                                # hash(frame from EtherType on) -> (ts, MAC)
    partners = defaultdict(set)                # repeater MAC -> devices it repeats
    repeats = defaultdict(int)                 # repeater MAC -> duplicate frames
    relay_unicast = defaultdict(int)           # ... of which reached us as unicast
    twice = 0                                  # same MAC, multicast + converted copy
    dup = {"frames": 0, "bytes": 0}            # every duplicate, left out of the counts
    n = 0
    for ts, frame in frames:
        n += 1
        t0 = ts if t0 is None else t0
        t1 = ts
        try:
            p = parse(frame)
        except Exception:                      # one hostile frame must not end the run
            p = {"len": len(frame), "src": "", "dst": "", "cast": "unicast",
                 "service": "unparsed"}
        src, dst, cast, svc, ln = p["src"], p["dst"], p["cast"], p["service"], p["len"]
        # Wi-Fi APs often convert multicast to unicast per client: the frame
        # is addressed to this MAC but the IP destination is still a group.
        l3 = p.get("ip_dst", "")
        conv = False                           # a group packet delivered as unicast to us
        if cast == "unicast" and l3:
            if l3 in ("255.255.255.255", bcast_ip):
                cast = "broadcast"
            elif ipaddress.ip_address(l3).is_multicast:
                cast = "multicast"
            if cast != "unicast":
                conv = True
                p["cast"] = cast
        who = src                             # the device the frame is credited to
        if cast != "unicast":
            # The same packet twice within a second is one packet: from another
            # MAC (a repeater, or an AP stamping its own MAC on the copy), or
            # from the same MAC once as multicast and once converted to unicast.
            # A device repeating itself the same way (mDNS probes) still counts.
            e = eui64_mac(p.get("ip_src", ""))
            h = hash(frame[12:])
            prev = recent.get(h)
            if prev and ts - prev[0] < 1.0 and (prev[1] != src or prev[2] != conv):
                dup["frames"] += 1
                dup["bytes"] += ln
                if prev[1] != src:
                    other = prev[1]
                    if (e and e == other) or (not e and len(partners[src]) >= len(partners[other])):
                        relay, orig, relay_conv = src, other, conv
                    else:
                        relay, orig, relay_conv = other, src, prev[2]
                    partners[relay].add(orig)
                    repeats[relay] += 1
                    senders[relay]["repeated"] += 1
                    if relay_conv:
                        relay_unicast[relay] += 1
                else:
                    twice += 1
                continue                       # same packet again: no double credit
            recent[h] = (ts, src, conv)
            if len(recent) > 4000:
                recent = {k: v for k, v in recent.items() if ts - v[0] < 2.0}
            if e and e != src:                 # only the repeated copy reached us
                who = e
                partners[src].add(e)
                senders[e]["via"].add(src)
            if conv:
                converted += 1
        if cast == "unicast":
            cls = "unicast-mine" if my_mac and my_mac in (src, dst) else "unicast-other"
        else:
            cls = cast
        totals[cls]["frames"] += 1
        totals[cls]["bytes"] += ln
        s = services[svc]
        s["frames"] += 1
        s["bytes"] += ln
        if cast != "unicast":
            s["bcast_frames"] += 1
            s["bcast_bytes"] += ln
        s["senders"].add(who)
        if "vlan" in p:
            vlans.add(p["vlan"])
        if svc.startswith("STP"):
            stp.add(src)
        if cls == "unicast-mine":
            peer = dst if src == my_mac else src
            m = mine[svc]
            m["frames"] += 1
            m["bytes"] += ln
            ip = p.get("ip_dst") if src == my_mac else p.get("ip_src")
            m["peers"].add(ip or peer)
        elif cls == "unicast-other":
            o = other_unicast[f"{src}>{dst}"]
            o["frames"] += 1
            o["bytes"] += ln
        snd = senders[who]
        if who == src:
            snd["direct"] += 1
        snd["frames"] += 1
        snd["bytes"] += ln
        if cast != "unicast":
            snd[cast] += 1
            snd["services"][svc] += 1
        ipsrc = p.get("ip_src") or p.get("arp_spa")
        if ipsrc and ipsrc not in ("0.0.0.0", "::"):
            if ":" not in ipsrc or ipsrc.startswith("fe80"):
                snd["ips"].add(ipsrc)
        # --- checks ---------------------------------------------------------
        if svc == "ARP" and "arp_op" in p:
            spa, tpa, sha = p["arp_spa"], p["arp_tpa"], p["arp_sha"]
            if spa != "0.0.0.0":
                ip_claims[spa].add(sha)
                if _offnet(spa, net):
                    arp_offnet[sha].add(spa)
            if p["arp_op"] == 1:
                arp_req[sha] += 1
                arp_targets[sha].add(tpa)
                if spa == tpa and spa != "0.0.0.0":
                    garp[sha] += 1
                elif _offnet(tpa, net) and spa != "0.0.0.0":
                    arp_offnet[sha].add(tpa)
            elif p["arp_op"] == 2 and spa == tpa:
                garp[sha] += 1
        v4 = p.get("ip_src", "")
        if v4 and ":" not in v4:
            if v4.startswith("169.254."):
                linklocal[who].add(v4)
            elif cast != "unicast" and v4 != "0.0.0.0" and _offnet(v4, net):
                offnet_src[who].add(v4)
            ip4_macs[v4].add(who)
        if "dhcp_type" in p:
            t = p["dhcp_type"]
            if t in ("OFFER", "ACK", "NAK") and p.get("sport") == 67:
                key = p.get("dhcp_server") or p.get("ip_src")
                d = dhcp_servers[key]
                d["macs"].add(src)
                d["msgs"] += 1
                if p.get("dhcp_router"):
                    d["routers"].add(p["dhcp_router"])
                if t == "NAK":
                    dhcp_nak[p.get("dhcp_chaddr", dst)] += 1
                else:
                    dhcp_offered.add(p.get("dhcp_chaddr", dst))
            elif t == "DISCOVER":
                dhcp_discover[p.get("dhcp_chaddr", src)] += 1
        if p.get("icmp6_type") == 134:          # a router is its address, not the MAC
            r = ra_routers[p.get("ip_src", "")]
            r["macs"].add(src)
            r["lifetime"] = max(r["lifetime"], p.get("ra_lifetime", 0))
        if cast == "multicast" and svc not in ("mDNS", "SSDP/UPnP", "LLMNR", "MLD",
                                               "IGMP", "WS-Discovery") \
                and p.get("ip_dst") and not svc.startswith("IPv6 "):
            g = mcast_groups[p["ip_dst"]]
            g["frames"] += 1
            g["bytes"] += ln
            g["senders"].add(src)

    dur = max((t1 - t0) if t0 is not None else 0.0, 1.0)
    per_min = 60.0 / dur
    issues = []

    def issue(sev, kind, title, detail, macs=(), fix=""):
        issues.append({"severity": sev, "kind": kind, "title": title, "detail": detail,
                       "macs": sorted(set(m for m in macs if m)), "fix": fix})

    # Repeaters: a MAC that re-sends two or more other devices' packets. ARP and
    # IPv4 from it are on behalf of the devices behind it, so per-MAC address
    # checks skip it unless nobody else is credited with that address.
    relays = {m for m, ps in partners.items() if len(ps) >= 2}

    def acting_for_others(mac, ip=None):
        if mac not in relays:
            return False
        return ip is None or bool(ip4_macs.get(ip, set()) - relays)

    group = totals["broadcast"]["frames"] + totals["multicast"]["frames"]
    # A relay whose every copy came to us as unicast is this machine's own
    # access point serving its Wi-Fi clients, not a repeater on the LAN.
    aps = {m for m in relays if relay_unicast[m] == repeats[m]}
    twice_all = twice + sum(repeats[m] for m in aps)
    if group and twice_all >= 10 and twice_all / group >= 0.03:
        ap_note = (f" {', '.join(sorted(aps))} also stamps its own MAC on some copies."
                   if aps else "")
        issue("info", "ap-double-delivery",
              "This machine's access point delivers broadcasts twice",
              f"{twice_all} of {group + twice_all} broadcast/multicast packets "
              f"({100 * twice_all / (group + twice_all):.0f}%) arrived twice: once as "
              f"multicast and once converted to unicast for this machine.{ap_note} "
              f"Each is counted once here.", sorted(aps),
              "Not a network fault. It's how the access point serves its own Wi-Fi "
              "clients (multicast-to-unicast, often a 'Multicast Rate: Auto' setting), "
              "and it costs a little airtime in that access point's cell only. For an "
              "exact view of the LAN, listen from a machine on Ethernet.")
    for mac in sorted(relays - aps):
        share = 100 * repeats[mac] / group if group else 0
        issue("low" if share >= 15 else "info", "repeater",
              "A Wi-Fi repeater re-sends other devices' broadcasts",
              f"{mac} re-sent {repeats[mac]} broadcast/multicast packets from "
              f"{len(partners[mac])} other devices ({share:.0f}% of all group traffic); "
              f"each goes over the air twice. Devices behind it can also appear under "
              f"its MAC (MAC translation).", [mac],
              "Normal for a plug-in repeater, at the cost of extra 2.4 GHz airtime. "
              "A wired access point (the repeater in AP mode on an Ethernet cable) or "
              "a mesh with a dedicated backhaul avoids it.")

    # Addressing --------------------------------------------------------------
    for ip, macs in sorted(ip_claims.items()):
        macs = (macs - relays) or macs
        if len(macs) > 1 and not _offnet(ip, net) and not ip.startswith("169.254."):
            issue("high", "duplicate-ip", f"Two devices claim {ip}",
                  f"ARP shows {len(macs)} MACs answering for {ip}: " + ", ".join(sorted(macs)),
                  macs, "One of them has a static IP inside the DHCP pool, or a stale "
                        "reservation. Give the static device an address outside the pool "
                        "(or a router reservation) and reboot the other.")
    for mac, ips in sorted(arp_offnet.items()):
        ips = sorted(ip for ip in ips if not acting_for_others(mac, ip))
        if not ips:
            continue
        issue("medium", "off-subnet", f"ARP for addresses outside {net}",
              f"{mac} used or looked for {', '.join(ips[:6])}"
              f"{' …' if len(ips) > 6 else ''} - not in this LAN ({net}).",
              [mac], "Usually a device with a leftover static IP, netmask or gateway "
                     "from an old router/subnet. Switch it to DHCP or correct the "
                     "static settings.")
    for mac, ips in sorted(offnet_src.items()):
        ips = sorted(ip for ip in ips if not acting_for_others(mac, ip))
        if mac in arp_offnet or not ips:
            continue
        issue("medium", "off-subnet", f"Broadcasts from an address outside {net}",
              f"{mac} sends broadcast/multicast from {', '.join(ips[:6])}.",
              [mac], "Leftover static IP from another network. Switch it to DHCP.")
    for mac, ips in sorted(linklocal.items()):
        ips = sorted(ip for ip in ips if not acting_for_others(mac, ip))
        if not ips:
            continue
        normal = sorted(ip for ip in senders[mac]["ips"]
                        if ":" not in ip and not ip.startswith("169.254.")
                        and not _offnet(ip, net))
        if normal:
            issue("info", "link-local", "Device also uses a 169.254 address",
                  f"{mac} uses {', '.join(ips)} alongside its normal address "
                  f"{', '.join(normal)}.", [mac], LINKLOCAL_OK)
        else:
            issue("medium", "link-local", "Device fell back to a 169.254 address",
                  f"{mac} is using {', '.join(ips)}: it did not get a DHCP lease.",
                  [mac], "Check its Wi-Fi signal/credentials, then reboot it; if many "
                         "devices do this the DHCP pool may be full.")
    if len(dhcp_servers) > 1:
        desc = "; ".join(f"{k} (via {', '.join(sorted(v['macs']))}, gateway "
                         f"{', '.join(sorted(v['routers'])) or '?'})"
                         for k, v in sorted(dhcp_servers.items()))
        issue("high", "rogue-dhcp", f"{len(dhcp_servers)} DHCP servers are answering",
              desc, [m for v in dhcp_servers.values() for m in v["macs"]],
              "Only the gateway should hand out addresses. Turn off DHCP on the other "
              "box (a second router, a mesh node in router mode, a Pi running dnsmasq).")
    for mac, cnt in sorted(dhcp_discover.items()):
        if cnt >= 3 and mac not in dhcp_offered:
            issue("medium", "dhcp-failing", "Device keeps asking for an address",
                  f"{mac} sent {cnt} DHCP DISCOVERs and no offer for it was seen.",
                  [mac], "The DHCP pool may be exhausted, or the device is on the edge "
                         "of Wi-Fi range. Check the gateway's lease list.")
    for mac, cnt in sorted(dhcp_nak.items()):
        issue("low", "dhcp-nak", "DHCP refused a device's address",
              f"{mac} got {cnt} DHCP NAK(s): it asked for an address from another network.",
              [mac], "Normal once after moving networks; repeated NAKs mean a stuck "
                     "lease - reboot the device.")
    routers = {ip: r for ip, r in ra_routers.items() if r["lifetime"] > 0}
    if len(routers) > 1:
        issue("medium", "multiple-ra", f"{len(routers)} IPv6 default routers advertise",
              "; ".join(f"{ip} (from {', '.join(sorted(r['macs']))})"
                        for ip, r in sorted(routers.items())),
              [m for r in routers.values() for m in r["macs"]],
              "Only the gateway should send router advertisements. An extender, mesh "
              "unit or second router doing it (often in 'router' rather than "
              "'repeater/AP' mode) can hand devices an IPv6 route that goes nowhere, "
              "so they stall before falling back to IPv4. Put it in repeater/AP mode "
              "or turn IPv6 off on it.")
    # Storms / chatter --------------------------------------------------------
    for mac, cnt in sorted(arp_req.items(), key=lambda x: -x[1]):
        rate = cnt * per_min
        distinct = len(arp_targets[mac])
        if mac == my_mac or mac in relays:
            continue
        if distinct >= 40:
            issue("low", "arp-scan", "Device is sweeping the subnet",
                  f"{mac} asked for {distinct} different addresses ({rate:.0f} ARP/min).",
                  [mac], "Expected from a scanner (netinv, Home Assistant, a NAS or "
                         "security camera hub). Otherwise, find out what it is.")
        elif rate > 60:
            issue("medium", "arp-storm", "Very chatty ARP",
                  f"{mac} sends {rate:.0f} ARP requests/min for {distinct} address(es).",
                  [mac], "Usually a device retrying a peer that left (stale cache, "
                         "a deleted smart-home device it still polls). Reboot it, and "
                         "remove dead devices from its app.")
    for mac, cnt in sorted(garp.items()):
        rate = cnt * per_min
        if rate > 10 and mac not in relays:
            issue("low", "garp", "Repeated gratuitous ARP",
                  f"{mac} announces its own address {rate:.0f} times/min.",
                  [mac], "Typical of a flapping Wi-Fi link or roaming between the "
                         "gateway and the extender. Check its signal.")
    for mac, snd in senders.items():
        for svc, limit in CHATTY.items():
            rate = snd["services"].get(svc, 0) * per_min
            if rate > limit:
                issue("medium", "chatty", f"Very chatty {svc}",
                      f"{mac} sends {rate:.0f} {svc} packets/min (more than {limit}/min "
                      f"is unusual).", [mac],
                      "Often a firmware bug or a stuck discovery loop. Update or reboot "
                      "the device; on Echo/Chromecast/Sonos/Roku a power cycle usually "
                      "clears it.")
    group_bps = (totals["broadcast"]["bytes"] + totals["multicast"]["bytes"]) * 8 / dur
    group_pps = (totals["broadcast"]["frames"] + totals["multicast"]["frames"]) / dur
    if group_pps > 100 or group_bps > 500_000:
        issue("medium", "broadcast-load", "High broadcast/multicast load",
              f"{group_pps:.0f} packets/s, {group_bps / 1000:.0f} kbit/s of broadcast + "
              f"multicast. On Wi-Fi these go out at the slowest rate and cost airtime "
              f"for every device.", [],
              "Fix the top senders below; turn on 'multicast to unicast' / IGMP "
              "snooping on the gateway or mesh if it offers it.")
    for grp, g in sorted(mcast_groups.items(), key=lambda x: -x[1]["bytes"]):
        bps = g["bytes"] * 8 / dur
        if bps > 200_000:
            issue("medium", "multicast-flood", f"Multicast stream to {grp} is flooded",
                  f"{bps / 1000:.0f} kbit/s to {grp} reaches this machine, which "
                  f"did not ask for it.", list(g["senders"]),
                  "IGMP snooping is missing on the switch/AP, so a video or audio "
                  "multicast stream goes to every port and Wi-Fi client.")
    flood = sum(v["frames"] for v in other_unicast.values())
    if flood > 50 and flood * per_min > 30:
        top = sorted(other_unicast.items(), key=lambda x: -x[1]["bytes"])[:3]
        issue("medium", "unicast-flood", "Unicast traffic for other devices reaches this one",
              f"{flood} frames ({sum(v['bytes'] for v in other_unicast.values()) // 1024} KB) "
              f"addressed to other MACs, e.g. " + ", ".join(k for k, _ in top),
              [k.split(">")[1] for k, _ in top],
              "A switch is flooding: its MAC table overflowed, a device went quiet "
              "(asymmetric routing), or there's a hub or a loop. Power-cycle unmanaged "
              "switches; check for a cable plugged into two ports.")
    # Hygiene ----------------------------------------------------------------
    legacy = [svc for svc in ("LLMNR", "NetBIOS-NS", "NetBIOS-DGM") if svc in services]
    if legacy:
        macs = set()
        for svc in legacy:
            macs |= services[svc]["senders"]
        macs -= relays
        issue("low", "legacy-name", "Legacy Windows name broadcasts (" + ", ".join(legacy) + ")",
              f"From {', '.join(sorted(macs))}. These answer to anyone on the LAN and are "
              "a classic way to steal Windows credentials (LLMNR/NBT-NS poisoning).", macs,
              "Turn it off where the device lets you; mDNS and DNS cover name lookups. "
              "Windows: Group Policy 'Turn off multicast name resolution' (LLMNR) and "
              "'Disable NetBIOS over TCP/IP'. NAS: the SMB/WINS or 'NetBIOS name "
              "service' setting. Printers: NetBIOS/WINS in the network settings. "
              "Macs send it while SMB file sharing is on.")
    if stp:
        issue("info", "stp", "A switch is sending spanning-tree frames",
              "STP from " + ", ".join(sorted(stp)) + " - a managed switch or mesh "
              "backhaul is protecting against loops.", stp, "")

    def _s(d):
        return {k: (sorted(v) if isinstance(v, set) else dict(v) if isinstance(v, defaultdict)
                    else v) for k, v in d.items()}

    issues.sort(key=lambda i: (SEV_RANK[i["severity"]], i["kind"]))
    return {
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t0 or time.time())),
        "seconds": round(dur, 1), "frames": n, "iface": iface, "my_mac": my_mac,
        "subnet": str(net), "totals": totals, "converted_to_unicast": converted,
        "services": {k: _s(v) | {"senders": len(v["senders"])} for k, v in services.items()},
        "mine": {k: _s(v) | {"peers": len(v["peers"])} for k, v in mine.items()},
        "senders": {k: _s(v) | {"via": sorted(v["via"]) if not v["direct"] else []}
                    for k, v in senders.items()},
        "multicast_groups": {k: _s(v) for k, v in mcast_groups.items()},
        "dhcp_servers": {k: _s(v) for k, v in dhcp_servers.items()},
        "ipv6_routers": {k: _s(v) for k, v in ra_routers.items()},
        "repeaters": {m: {"repeated": repeats[m], "for": sorted(partners[m])}
                      for m in sorted(relays - aps)},
        "access_points": sorted(aps),
        "duplicates": dup | {"twice": twice},
        "vlans": sorted(vlans),
        "issues": issues,
    }


def _offnet(ip, net):
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if a.version != 4 or a.is_link_local or a.is_multicast or a.is_unspecified \
            or a == ipaddress.ip_address("255.255.255.255"):
        return False
    return a not in net


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #
def _human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


SEV_RANK = {"high": 0, "medium": 1, "low": 2, "info": 3}


def refine(stats, lan_ips):
    """Second opinion from the inventory. lan_ips: {MAC: its normal LAN IP} for
    devices online now. A device on 169.254 that the router also lists at a
    normal address has a lease; the link-local one is a side address."""
    for i in stats["issues"]:
        known = [f"{lan_ips[m]}" for m in i["macs"] if lan_ips.get(m)]
        if i["kind"] == "link-local" and i["severity"] == "medium" and known:
            i.update(severity="info", title="Device also uses a 169.254 address",
                     detail=i["detail"].split(": it did not")[0] + f"; it also has {', '.join(known)} "
                            "(per the inventory), so it does have a lease.",
                     fix=LINKLOCAL_OK)
    stats["issues"].sort(key=lambda i: (SEV_RANK[i["severity"]], i["kind"]))
    return stats


def by_device(stats):
    """Devices behaving badly, worst first: [{mac, worst, issues: [{severity,
    kind, title}], per_min}]. Built from the issues, so a device named in two
    of them appears once with both."""
    dur = stats.get("seconds") or 1
    out = {}
    for i in stats.get("issues", []):
        for mac in i.get("macs", []):
            d = out.setdefault(mac, {"mac": mac, "worst": "info", "issues": [], "per_min": 0})
            d["issues"].append({"severity": i["severity"], "kind": i["kind"],
                                "title": i["title"]})
            if SEV_RANK[i["severity"]] < SEV_RANK[d["worst"]]:
                d["worst"] = i["severity"]
    for mac, d in out.items():
        s = stats.get("senders", {}).get(mac, {})
        d["per_min"] = round((s.get("broadcast", 0) + s.get("multicast", 0)) * 60 / dur, 1)
        d["issues"].sort(key=lambda x: SEV_RANK[x["severity"]])
    return sorted(out.values(), key=lambda d: (SEV_RANK[d["worst"]], -len(d["issues"]),
                                               -d["per_min"]))


def _named(text, names):
    for mac, nm in names.items():
        if mac in text:
            text = text.replace(mac, f"{nm} ({mac})")
    return text


def view(stats, names=None, ips=None, top=25):
    """What the dashboard's Traffic page shows: the stats with rates worked
    out, devices named, and the per-device list. names/ips: {MAC: value}."""
    names, ips = names or {}, ips or {}
    dur = stats.get("seconds") or 1

    def dev(mac):
        return {"mac": mac, "name": names.get(mac, ""), "ip": ips.get(mac, ""),
                "private": is_private_mac(mac)}

    def kbps(b):
        return round(b * 8 / dur / 1000, 2)

    group = sorted(({"service": k, "kbps": kbps(v.get("bcast_bytes", 0)),
                     "bytes": v.get("bcast_bytes", 0), "packets": v["bcast_frames"],
                     "devices": v["senders"]}
                    for k, v in stats.get("services", {}).items() if v.get("bcast_frames")),
                   key=lambda r: -r["bytes"])
    mine = sorted(({"service": k, "kbps": kbps(v["bytes"]), "bytes": v["bytes"],
                    "packets": v["frames"], "peers": v["peers"]}
                   for k, v in stats.get("mine", {}).items()), key=lambda r: -r["bytes"])
    senders = []
    for mac, v in stats.get("senders", {}).items():
        g = v.get("broadcast", 0) + v.get("multicast", 0)
        if not g:
            continue
        senders.append(dev(mac) | {
            "per_min": round(g * 60 / dur, 1), "broadcast": v.get("broadcast", 0),
            "multicast": v.get("multicast", 0),
            "services": sorted(v.get("services", {}).items(), key=lambda x: -x[1])[:4],
            "via": [names.get(m, m) for m in v.get("via", [])]})
    senders.sort(key=lambda r: -r["per_min"])
    issues = [{k: i[k] for k in ("severity", "kind", "title", "fix")}
              | {"detail": _named(i["detail"], names), "devices": [dev(m) for m in i["macs"]]}
              for i in stats.get("issues", [])]
    totals = {k: v | {"kbps": kbps(v["bytes"])} for k, v in stats.get("totals", {}).items()}
    return {
        "captured_at": stats.get("captured_at"), "seconds": stats.get("seconds"),
        "frames": stats.get("frames"), "where": stats.get("via") or stats.get("iface", ""),
        "iface": stats.get("iface", ""), "subnet": stats.get("subnet", ""),
        "totals": totals, "converted": stats.get("converted_to_unicast", 0),
        "duplicates": stats.get("duplicates") or {},
        "access_points": [dev(m) for m in stats.get("access_points", [])],
        "group_services": group[:top], "mine": mine[:top], "senders": senders[:top],
        "repeaters": [dev(m) | r for m, r in stats.get("repeaters", {}).items()],
        "issues": issues,
        "devices": [dev(d["mac"]) | d for d in by_device(stats)],
    }


def render(stats, names=None, top=12):
    """Plain-text report. names: {MAC: 'Friendly name'}."""
    names = names or {}

    def who(mac):
        nm = names.get(mac)
        if nm:
            return f"{nm} ({mac})"
        return f"{mac}{' [private MAC]' if is_private_mac(mac) else ''}"

    dur = stats["seconds"]
    t = stats["totals"]
    out = []
    w = out.append
    allb = sum(v["bytes"] for v in t.values()) or 1
    w(f"Traffic on {stats['iface'] or '?'} for {dur:.0f}s at {stats['captured_at']}: "
      f"{stats['frames']} frames, {_human(allb)}")
    for cls, label in (("broadcast", "broadcast"), ("multicast", "multicast"),
                       ("unicast-mine", "to/from this machine"),
                       ("unicast-other", "unicast for other devices")):
        v = t[cls]
        w(f"  {label:28} {v['frames']:7} frames  {_human(v['bytes']):>9}  "
          f"{v['bytes'] * 8 / dur / 1000:8.1f} kbit/s  {100 * v['bytes'] / allb:5.1f}%")
    if stats.get("converted_to_unicast"):
        w(f"  ({stats['converted_to_unicast']} broadcast/multicast packets arrived as unicast: "
          f"the access point converts them per client, and they're counted as group traffic)")
    d = stats.get("duplicates") or {}
    if d.get("frames"):
        w(f"  ({d['frames']} duplicate copies of the same packets ({_human(d['bytes'])}) "
          f"are left out of every count)")

    w("")
    w("1. Services by bandwidth")
    w("  Broadcast/multicast - every device on the LAN:")
    svcs = sorted(((k, v) for k, v in stats["services"].items() if v.get("bcast_frames")),
                  key=lambda x: -x[1]["bcast_bytes"])
    w(f"    {'service':30} {'kbit/s':>8} {'bytes':>9} {'packets':>7} {'devices':>7}")
    for svc, v in svcs[:top]:
        w(f"    {svc[:30]:30} {v['bcast_bytes'] * 8 / dur / 1000:8.1f} "
          f"{_human(v['bcast_bytes']):>9} {v['bcast_frames']:7} {v['senders']:7}")
    if stats["mine"]:
        w(f"  This machine's own traffic ({stats['iface']}):")
        for svc, v in sorted(stats["mine"].items(), key=lambda x: -x[1]["bytes"])[:top]:
            w(f"    {svc[:30]:30} {v['bytes'] * 8 / dur / 1000:8.1f} "
              f"{_human(v['bytes']):>9} {v['frames']:7}  {v['peers']} peer(s)")
    w("  (Other devices' unicast - streaming, cloud uploads - never reaches this "
      "machine on a switched or Wi-Fi network; only the gateway sees that.)")

    w("")
    w("2. Top broadcast/multicast senders")
    snd = sorted(stats["senders"].items(),
                 key=lambda x: -(x[1]["broadcast"] + x[1]["multicast"]))
    w(f"  {'device':50} {'per min':>8} {'bcast':>6} {'mcast':>6}  main services")
    for mac, v in snd[:top]:
        g = v["broadcast"] + v["multicast"]
        if not g:
            break
        main = ", ".join(f"{s} {c}" for s, c in
                         sorted(v["services"].items(), key=lambda x: -x[1])[:3])
        if v.get("via"):
            main += f"  [heard via {', '.join(names.get(m, m) for m in v['via'])}]"
        w(f"  {who(mac)[:50]:50} {g * 60 / dur:8.0f} {v['broadcast']:6} "
          f"{v['multicast']:6}  {main}")
    for mac, r in stats.get("repeaters", {}).items():
        w(f"  + {who(mac)} repeated {r['repeated']} packets for {len(r['for'])} "
          f"other devices (not counted above)")

    w("")
    w("3. Issues")
    if not stats["issues"]:
        w("  None found in this sample.")
    for i in stats["issues"]:
        w(f"  [{i['severity'].upper()}] {i['title']}")
        detail = i["detail"]
        for mac in i["macs"]:
            if mac in names:
                detail = detail.replace(mac, f"{names[mac]} ({mac})")
        w(f"      {detail}")
        if i["fix"]:
            w(f"      Fix: {i['fix']}")

    bad = [d for d in by_device(stats) if d["worst"] != "info"]
    w("")
    w("4. Devices to look at")
    if not bad:
        w("  None in this sample.")
    for d in bad:
        w(f"  [{d['worst'].upper():6}] {who(d['mac'])}")
        for i in d["issues"]:
            w(f"      - {i['title']}")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# standalone use (and the remote end of `netinv traffic --via`)
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# joins: who announced themselves on the LAN
# --------------------------------------------------------------------------- #
# A sleepy device (a pool sensor that wakes for two minutes to upload) can come
# and go between two polls, and a poll can't see what's gone. Joining the LAN
# isn't quiet though: DHCP and ARP are broadcast, so a listener hears every
# arrival the moment it happens.
DHCP_CLIENT_TYPES = ("DISCOVER", "REQUEST", "INFORM", "DECLINE", "RELEASE")


def _wanted(frame):
    """Cheap pre-check before parse(): ARP, or IPv4 UDP to/from port 67/68."""
    if len(frame) < 14:
        return False
    et, off = frame[12:14], 14
    if et in (b"\x81\x00", b"\x88\xa8") and len(frame) >= 18:
        et, off = frame[16:18], 18
    if et == b"\x08\x06":
        return True
    if et != b"\x08\x00" or len(frame) < off + 24 or frame[off + 9] != 17:
        return False
    l4 = off + (frame[off] & 0x0F) * 4
    ports = frame[l4:l4 + 4]
    return len(ports) == 4 and (ports[0:2] in (b"\x00\x43", b"\x00\x44")
                                or ports[2:4] in (b"\x00\x43", b"\x00\x44"))


def heard(frame):
    """(mac, ip, how) for a frame in which a device speaks for itself — a DHCP
    client message or an ARP request/reply — else None. ip may be ''."""
    if not _wanted(frame):
        return None
    p = parse(frame)
    if p.get("service") == "ARP":
        mac, ip = p.get("arp_sha", ""), p.get("arp_spa", "")
        how = "arp"
    elif p.get("dhcp_type") in DHCP_CLIENT_TYPES and p.get("dhcp_chaddr"):
        mac = p["dhcp_chaddr"]
        ip = p.get("dhcp_requested") or p.get("ip_src", "")
        how = "dhcp"
    else:
        return None
    if not mac or mac in ("00:00:00:00:00:00", "FF:FF:FF:FF:FF:FF") or int(mac[:2], 16) & 1:
        return None
    if ip.startswith("0.") or ip in ("255.255.255.255",):
        ip = ""
    return mac, ip, how


def listen(frames, out=sys.stdout, quiet=60):
    """Print one JSON line per device heard, at most once per `quiet` seconds
    each (ARP is chatty; the caller only needs to know a device was there)."""
    last = {}
    for ts, frame in frames:
        h = heard(frame)
        if not h:
            continue
        mac, ip, how = h
        if how != "dhcp" and mac in last and ts - last[mac] < quiet:
            continue
        last[mac] = ts
        out.write(json.dumps({"mac": mac, "ip": ip, "how": how, "ts": ts}) + "\n")
        out.flush()


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--capture", nargs=2, metavar=("IFACE", "SECONDS"),
                    help="capture live and print the stats JSON")
    ap.add_argument("--pcap", help="analyse a pcap file instead ('-' for stdin)")
    ap.add_argument("--subnet", default="192.168.1.0/24")
    ap.add_argument("--json", action="store_true", help="print JSON, not the report")
    ap.add_argument("--listen", nargs=2, metavar=("IFACE", "SECONDS"),
                    help="print a JSON line per device heard on DHCP/ARP (0 = forever)")
    a = ap.parse_args(argv)
    if a.listen:
        iface, secs = a.listen
        iface = iface if iface != "auto" else default_iface()
        try:
            listen(live(iface, float(secs) or float("inf")))
        except (KeyboardInterrupt, BrokenPipeError):
            pass
        return
    if a.pcap:
        stream = sys.stdin.buffer if a.pcap == "-" else open(a.pcap, "rb")
        stats = analyze(read_pcap(stream), subnet=a.subnet, iface=a.pcap)
    else:
        iface, secs = (a.capture or (default_iface(), "60"))
        iface = iface if iface != "auto" else default_iface()
        stats = analyze(live(iface, float(secs)), iface_mac(iface), a.subnet, iface)
    print(json.dumps(stats) if a.json or a.capture else render(stats))


if __name__ == "__main__":
    main()
