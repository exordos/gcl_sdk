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


import collections
import ipaddress
import json
import logging
import os
import re
import socket
import subprocess
import sys
import zlib

from gcl_sdk.agents.universal.drivers import evpn_records
from gcl_sdk.agents.universal.drivers import exceptions as driver_exc
from gcl_sdk.agents.universal.drivers.evpn import base
from gcl_sdk.agents.universal.drivers.evpn import sh
from gcl_sdk.agents.universal.drivers.evpn.hostns.fip import release_fips
from gcl_sdk.agents.universal.drivers.evpn.hostns.firewall import (
    ensure_fabric_guard,
    ensure_transfer_forwarding,
)
from gcl_sdk.agents.universal.drivers.evpn.hostns.ns import (
    ensure_rule,
    ensure_vni_ns,
    iptables_cmd,
    lookup_local_vlan,
    nf_port,
    nf_vlan_key,
    release_local_vlan,
    vni_ns,
)

LOG = logging.getLogger(__name__)


def egress_leg(vni: int) -> str:
    """Root-side end of the gateway veth, plugged into the EVPN bridge."""
    return "gw%d-br" % vni


def client_conf(mac, routes, vni, ofport, imp_rt, exp_rt) -> str:
    """One evpn_connector client: an L3 endpoint on ``ofport`` of the EVPN
    bridge, announcing ``routes``.
    """
    return json.dumps(
        {
            "cfg_type": "l3",
            "mac": mac,
            "routes": routes,
            "vni": vni,
            "ofport": ofport,
            "type": "flat",
            "tag": 0,
            "imp_rt": list(imp_rt),
            "exp_rt": list(exp_rt),
        },
        indent=1,
        sort_keys=True,
    )


def egress_conf_path(vni: int) -> str:
    return os.path.join(base.CLIENT_CONF_DIR, "gw%d.json" % vni)


def egress_leg_plugged(vni: int) -> bool:
    """True while the gateway leg is on the EVPN bridge with a real ofport."""
    try:
        return sh.ofport(egress_leg(vni)) is not None
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def egress_transfer(vni: int) -> tuple[str, str, str]:
    """Per-VNI transfer /30 between the SNAT namespace and the root ns.

    Returns ``(cidr, root_ip, ns_ip)``. Keep base.EGRESS_TRANSFER_BASE
    clear of the host's real underlay ranges.
    """
    off = (vni % 16384) * 4
    hi, lo = off >> 8, off & 0xFF
    first, second = base.EGRESS_TRANSFER_BASE
    prefix = "%d.%d.%d" % (first, second, hi)
    return (
        "%s.%d/30" % (prefix, lo),
        "%s.%d" % (prefix, lo + 1),
        "%s.%d" % (prefix, lo + 2),
    )


def egress_exp_rt(as_number: str, vni: int) -> str:
    """Host-unique, imported-by-nobody export RT for the egress leg.

    Otherwise local and remote copies of the prefix form an ECMP group and
    egress hairpins through a foreign host (decision 6). Hashes the full
    underlay IPv4 address (or hostname) together with the full VNI into the
    31-bit high-bit-set space so hosts across different /16 underlays and
    VNIs 32768 apart do not collide.
    """
    try:
        out = sh.ip("-json", "route", "get", base.DEFAULT_ROUTE_PROBE_IP)
        host_key = str(json.loads(out)[0]["prefsrc"])
    except (
        subprocess.CalledProcessError,
        FileNotFoundError,
        KeyError,
        IndexError,
        TypeError,
        ValueError,
    ):
        host_key = socket.gethostname()
    digest = zlib.crc32(f"{host_key}:{vni}".encode()) & 0x7FFFFFFF
    return "%s:%d" % (as_number, 0x80000000 | digest)


def _ofports_in_use() -> set[int]:
    """Assigned OVS ofport numbers on this host; empty if unreadable."""
    out = sh.try_run(
        [base.OVSVSCTL_BIN, "--bare", "--columns=ofport", "list", "Interface"]
    )
    if not out:
        return set()
    return {int(tok) for tok in out.split() if tok.isdigit()}


def egress_ofport_request(vni: int) -> int:
    """Pick a high, collision-free ofport_request for ``gw<vni>-br``.

    Starts at ``EGRESS_OFPORT_BASE + vni % 10000`` and probes upward if
    another interface already holds that ofport (e.g. two VNIs congruent
    mod 10000 on the same host).
    """
    used = _ofports_in_use()
    candidate = base.EGRESS_OFPORT_BASE + (vni % 10000)
    limit = 65279
    while candidate in used and candidate <= limit:
        candidate += 1
    if candidate > limit:
        for slot in range(
            base.EGRESS_OFPORT_BASE, base.EGRESS_OFPORT_BASE + (vni % 10000)
        ):
            if slot not in used:
                return slot
        raise driver_exc.InvalidDataPlaneObjectError(obj={"vni": vni})
    return candidate


def egress_port_path(vni: int, port_uuid: object) -> str:
    """A port's gateway declaration, separate from the connector's clients."""
    return os.path.join(base.EGRESS_RECORDS_DIR, str(vni), str(port_uuid) + ".json")


class _EgressDemand:
    """Gateway and MTU contributions of this VNI's ports during one cycle."""

    def __init__(self, settings, nf_ports):
        self._ports = {}
        self._nf_ports = set()
        self._gateways = collections.Counter()
        self._mtus = collections.Counter()
        self.applied = None
        for name, spec in settings.items():
            self.replace(name, spec, name in nf_ports)

    @staticmethod
    def _spec(dhcp):
        cidr = dhcp.get("cidr")
        gateway = evpn_records.default_gateway(dhcp.get("routers"))
        if not cidr or not gateway:
            return None
        interface = ipaddress.IPv4Interface("%s/%s" % (gateway, cidr.split("/", 1)[1]))
        return str(interface), int(dhcp.get("mtu") or 1450)

    def replace(self, name, spec, nf_record):
        previous = self._ports.get(name)
        current = self._spec(spec or {})
        if nf_record:
            self._nf_ports.add(name)
        else:
            self._nf_ports.discard(name)
        if name in self._ports and previous == current:
            return
        for counter, old, new in (
            (
                self._gateways,
                previous[0] if previous else None,
                current[0] if current else None,
            ),
            (
                self._mtus,
                previous[1] if previous else None,
                current[1] if current else None,
            ),
        ):
            if old is not None:
                counter[old] -= 1
                if not counter[old]:
                    del counter[old]
            if new is not None:
                counter[new] += 1
        self._ports[name] = current

    def forget(self, name):
        self.replace(name, {}, False)
        self._ports.pop(name)

    def render(self, dhcp):
        gateways, contested = {}, set()
        for address in self._gateways:
            ip = address.split("/")[0]
            if ip in gateways:
                contested.add(ip)
            gateways[ip] = address
        current = self._spec(dhcp or {})
        mtus = self._mtus.keys()
        if current:
            ip = current[0].split("/")[0]
            gateways[ip] = current[0]
            contested.discard(ip)
            mtus = (*mtus, current[1])
        if contested:
            # Preserve file order while old and new prefixes coexist.
            for name in sorted(
                self._ports, key=lambda name: (name not in self._nf_ports, name)
            ):
                spec = self._ports[name]
                if spec and spec[0].split("/")[0] in contested:
                    gateways[spec[0].split("/")[0]] = spec[0]
        return gateways, str(min(mtus, default=1450))


def _egress_demand(vni: int) -> _EgressDemand:
    if (
        sys.modules[__package__]._EGRESS_DEMANDS is not None
        and vni in sys.modules[__package__]._EGRESS_DEMANDS
    ):
        return sys.modules[__package__]._EGRESS_DEMANDS[vni]
    settings = {}
    nf_dir = os.path.join(base.NF_RECORDS_DIR, str(vni))
    for name in sorted(os.listdir(nf_dir)) if os.path.isdir(nf_dir) else []:
        if not name.endswith(".json") or name.startswith(evpn_records.NF_CONFIG_PREFIX):
            continue
        with open(os.path.join(nf_dir, name)) as stream:
            settings[name] = json.load(stream)
    nf_ports = set(settings)
    directory = os.path.dirname(egress_port_path(vni, "unused"))
    for name in sorted(os.listdir(directory)) if os.path.isdir(directory) else []:
        if name.endswith(".json"):
            with open(os.path.join(directory, name)) as stream:
                settings[name] = json.load(stream)
    demand = _EgressDemand(settings, nf_ports)
    if sys.modules[__package__]._EGRESS_DEMANDS is not None:
        sys.modules[__package__]._EGRESS_DEMANDS[vni] = demand
    return demand


def forget_egress_port(vni: int, port_uuid: object) -> None:
    """Remove a detached port's gateway demand; retain gateways used by peers."""
    sh.remove(egress_port_path(vni, port_uuid))
    if (
        sys.modules[__package__]._EGRESS_DEMANDS is not None
        and vni in sys.modules[__package__]._EGRESS_DEMANDS
    ):
        demand = sys.modules[__package__]._EGRESS_DEMANDS[vni]
        name = str(port_uuid) + ".json"
        demand.forget(name)
        nf_record = os.path.join(base.NF_RECORDS_DIR, str(vni), name)
        if os.path.exists(nf_record):
            with open(nf_record) as stream:
                demand.replace(name, json.load(stream), True)
    if os.path.exists(egress_conf_path(vni)):
        with open(egress_conf_path(vni)) as stream:
            conf = json.load(stream)
        # No current port: the remaining records own the shared gateway.
        ensure_vni_egress(vni, {}, conf.get("imp_rt") or [])


def _sync_egress_gateways(vni: int, gateways: dict, mtu: str, imp_rt: list) -> None:
    """Change gateway addresses without deleting shared links, NAT or FIPs."""
    path = egress_conf_path(vni)
    with open(path) as stream:
        conf = json.load(stream)
    ns = vni_ns(vni)
    gateway_link = "gw%d" % vni
    desired = ["%s/32" % ip for ip in sorted(gateways)] + ["0.0.0.0/0"]
    old_ips = {
        route.split("/")[0] for route in conf.get("routes", []) if route.endswith("/32")
    }
    for address in gateways.values():
        sh.ns_ip(ns, "addr", "replace", address, "dev", gateway_link)
    stale = old_ips - gateways.keys()
    if stale:
        addresses = json.loads(
            sh.ns_ip(ns, "-json", "addr", "show", "dev", gateway_link)
        )
        for link in addresses:
            for address in link.get("addr_info", []):
                if address.get("family") == "inet" and address.get("local") in stale:
                    sh.ns_ip(
                        ns,
                        "addr",
                        "del",
                        "%s/%s" % (address["local"], address["prefixlen"]),
                        "dev",
                        gateway_link,
                    )
    sh.ns_ip(ns, "link", "set", gateway_link, "mtu", mtu)
    gw_br = egress_leg(vni)
    sh.ip("link", "set", gw_br, "mtu", mtu)
    sh.ovs("set", "interface", gw_br, "mtu_request=%s" % mtu)
    conf["routes"] = desired
    conf["imp_rt"] = list(imp_rt)
    sh.write_if_changed(path, json.dumps(conf, indent=1, sort_keys=True))


def ensure_vni_egress(
    vni: int, dhcp: dict, imp_rt: list[str], port_uuid: object | None = None
) -> None:
    """Anycast gateway + DVR egress for a VNI (design decision 6).

    The namespace holds the gateway on a veth leg plugged into the EVPN
    bridge; egress is masqueraded in the namespace and again in the root.
    Skipped when the CP subnet defines no gateway.
    """
    if port_uuid is not None:
        sh.write_if_changed(
            egress_port_path(vni, port_uuid), json.dumps(dhcp or {}, sort_keys=True)
        )
    demand = _egress_demand(vni)
    if port_uuid is not None:
        name = str(port_uuid) + ".json"
        demand.replace(
            name,
            dhcp,
            os.path.exists(os.path.join(base.NF_RECORDS_DIR, str(vni), name)),
        )
    gateways, mtu = demand.render(dhcp)
    if not imp_rt:
        return
    if not gateways:
        # A remaining peer may still own FIPs. Whole egress collection belongs
        # to the last guest on the VNI, not the last explicit gateway demand.
        return
    desired = (tuple(sorted(gateways.items())), mtu, tuple(imp_rt))
    if demand.applied == desired and vni in sys.modules[__package__]._GUARDED_VNIS:
        return
    demand.applied = None
    gw_ip = sorted(gateways)[0]
    ns = ensure_vni_ns(vni)
    # Above the early return: an existing egress needs the guard and the
    # forwarding re-asserted too (libvirt re-adds its REJECT).
    if vni not in sys.modules[__package__]._GUARDED_VNIS:
        ensure_fabric_guard(vni)
        ensure_transfer_forwarding(vni)
        sys.modules[__package__]._GUARDED_VNIS.add(vni)
    conf = egress_conf_path(vni)
    if os.path.exists(conf):
        if (
            sys.modules[__package__].egress_leg_plugged(vni)
            and sys.modules[__package__].link_in_ns(ns, "gw%d" % vni) is not None
        ):
            sys.modules[__package__]._sync_egress_gateways(vni, gateways, mtu, imp_rt)
            demand.applied = desired
            return
        LOG.info("evpn: egress for vni %d is stale, rebuilding", vni)
        sys.modules[__package__].gc_vni_egress(vni)
    else:
        # Config is written last: a half-failed build leaves veths that
        # would make `link add` fail forever.
        remove_egress_links(vni)

    gw = "gw%d" % vni
    gw_br = egress_leg(vni)
    upl = "upl%d" % vni
    upl_ns = "%s-ns" % upl
    tr_cidr, tr_root, tr_ns = egress_transfer(vni)
    transfer_mtu = str(max(base.TRANSPORT_MTU, int(mtu)))

    sh.ip("link", "add", gw, "type", "veth", "peer", "name", gw_br)
    sh.ip("link", "set", gw, "netns", ns)
    sh.ns_ip(ns, "link", "set", gw, "mtu", mtu)
    sh.ns_ip(ns, "link", "set", gw, "up")
    for address in gateways.values():
        sh.ns_ip(ns, "addr", "replace", address, "dev", gw)
    sh.ip("link", "set", gw_br, "mtu", mtu)
    sh.ip("link", "set", gw_br, "up")
    # High per-VNI ofport: evpn_connector silently drops a client whose
    # ofport collides with a guest patch's.
    sh.ovs(
        "--may-exist",
        "add-port",
        base.EVPN_BRIDGE,
        gw_br,
        "--",
        "set",
        "interface",
        gw_br,
        "ofport_request=%d" % egress_ofport_request(vni),
        "mtu_request=%s" % mtu,
    )
    # Transfer leg to the root namespace + double NAT
    sh.ip("link", "add", upl, "type", "veth", "peer", "name", upl_ns)
    sh.ip("link", "set", upl_ns, "netns", ns)
    sh.ip("link", "set", upl, "mtu", transfer_mtu)
    sh.ip("addr", "replace", "%s/30" % tr_root, "dev", upl)
    sh.ip("link", "set", upl, "up")
    sh.ns_ip(ns, "link", "set", upl_ns, "mtu", transfer_mtu)
    sh.ns_ip(ns, "addr", "replace", "%s/30" % tr_ns, "dev", upl_ns)
    sh.ns_ip(ns, "link", "set", upl_ns, "up")
    sh.ns_ip(ns, "link", "set", "lo", "up")
    sh.ns_ip(ns, "route", "replace", "default", "via", tr_root)
    sh.ns_run(ns, "sysctl", "-qw", "net.ipv4.ip_forward=1")
    ensure_rule("POSTROUTING", "-o", upl_ns, "-j", "MASQUERADE", ns=ns)
    ensure_rule("POSTROUTING", "-s", tr_cidr, "-j", "MASQUERADE")
    # Clamp TCP MSS dynamically to the egress route MTU: leaves jumbo paths
    # untouched while preventing PMTUD blackholes toward 1500-MTU uplinks.
    mss_clamp = (
        "-p",
        "tcp",
        "--tcp-flags",
        "SYN,RST",
        "SYN",
        "-j",
        "TCPMSS",
        "--clamp-mss-to-pmtu",
    )
    ensure_rule("FORWARD", *mss_clamp, ns=ns, table="mangle")
    ensure_rule("FORWARD", "-i", upl, *mss_clamp, table="mangle")
    ensure_rule("FORWARD", "-o", upl, *mss_clamp, table="mangle")

    ofport = sh.ofport(gw_br)
    if ofport is None:
        raise driver_exc.InvalidDataPlaneObjectError(obj={"port": gw_br})
    mac = sh.ns_run(ns, "cat", "/sys/class/net/%s/address" % gw).strip()
    as_number = str(imp_rt[0]).split(":", 1)[0]
    sh.write_atomic(
        conf,
        client_conf(
            mac,
            ["%s/32" % ip for ip in sorted(gateways)] + ["0.0.0.0/0"],
            vni,
            ofport,
            imp_rt,
            [egress_exp_rt(as_number, vni)],
        ),
    )
    demand.applied = desired
    LOG.info("evpn: egress gateway for vni %d ready (%s)", vni, gw_ip)


def vni_in_use(vni: int, skip_uuid: object) -> bool:
    """True while any other guest client config still carries this VNI."""
    if sys.modules[__package__]._CLIENTS is not None:
        if "by_uuid" not in sys.modules[__package__]._CLIENTS:
            by_uuid, by_vni = {}, collections.defaultdict(set)
            try:
                names = os.listdir(base.CLIENT_CONF_DIR)
            except FileNotFoundError:
                names = []
            for name in names:
                if not name.endswith(".json") or re.fullmatch(r"gw\d+\.json", name):
                    continue
                try:
                    with open(os.path.join(base.CLIENT_CONF_DIR, name)) as stream:
                        client_vni = json.load(stream).get("vni")
                    if not isinstance(client_vni, int):
                        continue
                    by_uuid[name] = client_vni
                    by_vni[client_vni].add(name)
                except (OSError, ValueError):
                    continue
            sys.modules[__package__]._CLIENTS.update(by_uuid=by_uuid, by_vni=by_vni)
        names = sys.modules[__package__]._CLIENTS["by_vni"].get(vni, set())
        return len(names) > int("%s.json" % skip_uuid in names)
    try:
        names = os.listdir(base.CLIENT_CONF_DIR)
    except FileNotFoundError:
        return False
    for name in names:
        if not name.endswith(".json") or name == "gw%d.json" % vni:
            continue
        if name == "%s.json" % skip_uuid:
            continue
        try:
            with open(os.path.join(base.CLIENT_CONF_DIR, name)) as fl:
                if json.load(fl).get("vni") == vni:
                    return True
        except (OSError, ValueError):
            continue
    return False


def record_client(port_uuid: object, vni: int | None) -> None:
    """Update the cycle's occupancy index after a successful file mutation."""
    if (
        sys.modules[__package__]._CLIENTS is None
        or "by_uuid" not in sys.modules[__package__]._CLIENTS
    ):
        return
    name = "%s.json" % port_uuid
    previous = sys.modules[__package__]._CLIENTS["by_uuid"].pop(name, None)
    if previous in sys.modules[__package__]._CLIENTS["by_vni"]:
        sys.modules[__package__]._CLIENTS["by_vni"][previous].discard(name)
    if vni is not None:
        sys.modules[__package__]._CLIENTS["by_uuid"][name] = vni
        sys.modules[__package__]._CLIENTS["by_vni"][vni].add(name)


def gc_vni_egress(vni: int) -> None:
    """Remove this VNI's egress wiring (best-effort), keeping its namespace.

    The namespace goes with the VNI's last guest (`gc_vni`).
    """
    if (
        sys.modules[__package__]._EGRESS_DEMANDS is not None
        and vni in sys.modules[__package__]._EGRESS_DEMANDS
    ):
        sys.modules[__package__]._EGRESS_DEMANDS[vni].applied = None
    tr_cidr, _, _ = egress_transfer(vni)
    sh.remove(egress_conf_path(vni))
    # Before the links: the kernel drops their routes with them, and those
    # routes are how this VNI's floating addresses are found.
    release_fips(vni, keep=set())
    remove_egress_links(vni)
    sh.try_run(iptables_cmd("-D", "POSTROUTING", "-s", tr_cidr, "-j", "MASQUERADE"))
    upl = "upl%d" % vni
    for flag in ("-i", "-o"):
        sh.try_run(
            iptables_cmd(
                "-D",
                "FORWARD",
                flag,
                upl,
                "-p",
                "tcp",
                "--tcp-flags",
                "SYN,RST",
                "SYN",
                "-j",
                "TCPMSS",
                "--clamp-mss-to-pmtu",
                table="mangle",
            )
        )


def remove_egress_links(vni: int) -> None:
    """The veth pairs and the bridge port of a VNI's egress, if any exist."""
    ns = vni_ns(vni)
    for cmd in (
        [
            base.OVSVSCTL_BIN,
            "--if-exists",
            "del-port",
            base.EVPN_BRIDGE,
            egress_leg(vni),
        ],
        [base.IP_BIN, "link", "del", egress_leg(vni)],
        [base.IP_BIN, "link", "del", "upl%d" % vni],
        # The gateway leg lives inside the namespace, which stays.
        [base.IP_BIN, "netns", "exec", ns, base.IP_BIN, "link", "del", "gw%d" % vni],
    ):
        sh.try_run(cmd)


def gc_vni(vni: int) -> None:
    """Collect a VNI's whole footprint on this host: its last guest is gone."""
    sys.modules[__package__]._GUARDED_VNIS.discard(vni)
    if sys.modules[__package__]._NF_PORTS is not None:
        sys.modules[__package__]._NF_PORTS.pop(vni, None)
    sys.modules[__package__].gc_vni_egress(vni)
    if sys.modules[__package__]._EGRESS_DEMANDS is not None:
        sys.modules[__package__]._EGRESS_DEMANDS.pop(vni, None)
    sh.try_run(
        [base.OVSVSCTL_BIN, "--if-exists", "del-port", base.BR_INT, nf_port(vni)]
    )
    # Or the VLAN map leaks an entry per VNI ever served.
    release_local_vlan(nf_vlan_key(vni))
    sh.try_run([base.IP_BIN, "netns", "del", vni_ns(vni)])


def gc_guest(port_uuid: object) -> None:
    """Tear down a guest's patch pair and VLAN (best-effort); see `gc_vni`."""
    vlan = lookup_local_vlan(port_uuid)
    if vlan is None:
        return
    for cmd in (
        [base.OVSVSCTL_BIN, "--if-exists", "del-port", base.BR_INT, "pi%d" % vlan],
        [base.OVSVSCTL_BIN, "--if-exists", "del-port", base.EVPN_BRIDGE, "pe%d" % vlan],
    ):
        if sh.try_run(cmd) is None:
            return
    release_local_vlan(port_uuid)
