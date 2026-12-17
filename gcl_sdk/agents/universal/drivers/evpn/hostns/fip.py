#    Copyright 2026 Genesis Corporation.
#
#    All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.


import ipaddress
import json
import logging
import re
import socket
import struct
import subprocess
import sys

from gcl_sdk.agents.universal.drivers.evpn import base
from gcl_sdk.agents.universal.drivers.evpn import sh
from gcl_sdk.agents.universal.drivers.evpn.hostns import firewall
from gcl_sdk.agents.universal.drivers.evpn.hostns import ns as hostns_ns

LOG = logging.getLogger(__name__)


def fip_tag(uuid: object) -> str:
    return "evpn-fip-%s" % uuid


def fip_link(public: str) -> str | None:
    """The interface a floating address is on-link on, if it is on one.

    Where (and whether) to proxy-ARP for it; routed-in addresses need none.
    Read from interface addresses, not `ip route get`, which returns our own
    host route and yields a false "missing" that reinstalls forever.
    """
    try:
        target = ipaddress.ip_address(str(public))
    except (ValueError, TypeError):
        return None
    for ifname, local, plen in firewall._inet_addresses() or ():
        if ifname == "lo" or plen is None:
            continue
        try:
            segment = ipaddress.ip_network("%s/%s" % (local, plen), strict=False)
        except ValueError:
            continue
        if target in segment:
            return ifname
    return None


def ensure_fip_arp(public: str) -> None:
    """Answer for a floating address on the segment it belongs to.

    A per-address proxy entry, never the `proxy_arp` sysctl (which answers
    for every routed prefix), and never `ip addr add` (which would expose
    the host's own services on it).
    """
    link = sys.modules[__package__].fip_link(public)
    if not link:
        return
    cmd = [base.IP_BIN, "neigh", "replace", "proxy", public, "dev", link]
    if sh.try_run(cmd) is None:
        LOG.warning("evpn: could not answer for floating address %s", public)


# Ethernet and ARP, enough to say "this address is here now" and no more.
_ETH_P_ARP = 0x0806
_ARP_REQUEST = 1
_BROADCAST = b"\xff" * 6


def _link_mac(link: str) -> str | None:
    try:
        info = json.loads(sh.ip("-json", "link", "show", link))[0]
    except (
        subprocess.CalledProcessError,
        FileNotFoundError,
        ValueError,
        IndexError,
        KeyError,
    ):
        return None
    return info.get("address")


def announce_fip(public: str) -> None:
    """Send a gratuitous ARP for a floating address that just moved here.

    Otherwise peers keep the old host's MAC until the cache ages out.
    Best-effort: failure only costs that wait.
    """
    link = sys.modules[__package__].fip_link(public)
    if not link:
        return
    mac = _link_mac(link)
    if not mac:
        return
    try:
        hw = bytes.fromhex(mac.replace(":", ""))
        addr = socket.inet_aton(public)
    except (ValueError, OSError):
        return
    arp = struct.pack("!HHBBH", 1, 0x0800, 6, 4, _ARP_REQUEST)
    arp += hw + addr + b"\x00" * 6 + addr
    frame = _BROADCAST + hw + struct.pack("!H", _ETH_P_ARP) + arp
    try:
        with socket.socket(
            socket.AF_PACKET, socket.SOCK_RAW, socket.htons(_ETH_P_ARP)
        ) as sock:
            sock.bind((link, 0))
            sock.send(frame)
    except OSError as e:
        LOG.info("evpn: could not announce %s on %s: %s", public, link, e)


def proxied_fips() -> dict[str, str]:
    """Floating addresses this host answers for, and where."""
    out = sh.run([base.IP_BIN, "neigh", "show", "proxy"])
    proxied = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and "dev" in parts:
            proxied[parts[0]] = parts[parts.index("dev") + 1]
    return proxied


def delete_fip_arp(public: str) -> None:
    """Stop answering for an address, wherever this host was answering."""
    link = proxied_fips().get(public)
    if link:
        sh.run([base.IP_BIN, "neigh", "del", "proxy", public, "dev", link])


def fip_rules(vni: int) -> str:
    """The nat rules of this VRF's egress namespace."""
    ns = hostns_ns.vni_ns(vni)
    rules = sys.modules[__package__]._iptables_save(ns, "nat")
    if rules is not None:
        return rules
    namespaces = sh.run([base.IP_BIN, "netns", "list"])
    if ns in {line.split()[0] for line in namespaces.splitlines() if line.split()}:
        raise RuntimeError("Cannot read NAT rules of %s" % ns)
    return ""


#: `-A PREROUTING -d <public>/32 ... -j DNAT --to-destination <private>`
_FIP_DNAT_RE = re.compile(
    r"-d (\d+\.\d+\.\d+\.\d+)\S*\s.*--to-destination (\d+\.\d+\.\d+\.\d+)"
)


def fip_mappings(tag: str, vni: int) -> set:
    """The (public, private) pairs this port's rules already program."""
    pairs = set()
    for line in sys.modules[__package__].fip_rules(vni).splitlines():
        if tag not in line or not line.startswith("-A "):
            continue
        found = _FIP_DNAT_RE.search(line)
        if found:
            pairs.add((found.group(1), found.group(2)))
    return pairs


def delete_fip_rules(tag: str, vni: int) -> None:
    """Delete this port's FIP rules by comment."""
    ns = hostns_ns.vni_ns(vni)
    for line in sys.modules[__package__].fip_rules(vni).splitlines():
        if tag in line and line.startswith("-A "):
            sh.run(hostns_ns.iptables_cmd("-D", *line[len("-A ") :].split(), ns=ns))
    release_unclaimed_fips(vni)


def release_unclaimed_fips(vni: int) -> None:
    """Drop root-side routes/ARP of this VNI's floating addresses no DNAT claims.

    Only routes via this VNI's transfer are considered, so an address that
    moved to another guest or VNI keeps its root half.
    """
    claimed = {
        found.group(1)
        for found in map(
            _FIP_DNAT_RE.search, sys.modules[__package__].fip_rules(vni).splitlines()
        )
        if found
    }
    release_fips(vni, keep=claimed)


def release_fips(vni: int, keep: set) -> None:
    """Drop the root halves of this VNI's floating addresses but ``keep``."""
    _, _tr_root, tr_ns = sys.modules[__package__].egress_transfer(vni)
    routes = sh.run([base.IP_BIN, "route", "show", "via", tr_ns])
    for public in re.findall(r"^(\d+\.\d+\.\d+\.\d+)(?:/32)? ", routes, re.M):
        if public in keep:
            continue
        # Keep ARP while another VNI routes it. Retain our route until ARP
        # cleanup succeeds so a failed attempt can find the address again.
        routed = sh.run([base.IP_BIN, "route", "show", "%s/32" % public])
        other_routes = [
            line
            for line in routed.splitlines()
            if line.strip()
            and not re.search(r"\bvia %s(?:\s|$)" % re.escape(tr_ns), line)
        ]
        if not other_routes:
            sys.modules[__package__].delete_fip_arp(public)
        sh.run([base.IP_BIN, "route", "del", "%s/32" % public, "via", tr_ns])


def ensure_fip_root(public: str, tr_ns: str) -> None:
    """Root half of a floating address: ARP answer and host route (replaces)."""
    ensure_fip_arp(public)
    sh.ip("route", "replace", "%s/32" % public, "via", tr_ns)


def ensure_fip_nat(private_ip: str, fips: list, tag: str, vni: int) -> None:
    """Program 1:1 NAT for each floating IP bound to a guest.

    DNAT/SNAT inside the VRF's egress namespace (tenant CIDRs overlap), plus
    a root host route into it. Rules carry the port's ``tag`` comment.
    """
    wanted = {
        (str(fip["public"]), private_ip) for fip in fips or [] if fip.get("public")
    }
    _, _tr_root, tr_ns = sys.modules[__package__].egress_transfer(vni)
    if wanted and fip_mappings(tag, vni) == wanted:
        # Unchanged: rebuilding would open a DNAT gap. Re-assert the root
        # half, or a lost ARP answer/route stays "missing" forever.
        for public, _private in sorted(wanted):
            ensure_fip_root(public, tr_ns)
        return
    sys.modules[__package__].delete_fip_rules(tag, vni)
    if not fips:
        return
    ns = hostns_ns.vni_ns(vni)
    for fip in fips or []:
        public = fip.get("public")
        if not public:
            continue
        ensure_fip_root(public, tr_ns)
        sys.modules[__package__].announce_fip(public)
        comment = ("-m", "comment", "--comment", tag)
        hostns_ns.iptables(
            "-I",
            "PREROUTING",
            "-d",
            public,
            *comment,
            "-j",
            "DNAT",
            "--to-destination",
            private_ip,
            ns=ns,
        )
        # At the head, above the namespace's blanket masquerade.
        hostns_ns.iptables(
            "-I",
            "POSTROUTING",
            "-s",
            private_ip,
            *comment,
            "-j",
            "SNAT",
            "--to-source",
            public,
            ns=ns,
        )
