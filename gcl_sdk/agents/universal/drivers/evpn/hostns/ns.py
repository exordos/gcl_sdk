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


import json
import logging
import subprocess
import sys

from gcl_sdk.agents.universal.drivers import evpn_records
from gcl_sdk.agents.universal.drivers import exceptions as driver_exc
from gcl_sdk.agents.universal.drivers.evpn import base
from gcl_sdk.agents.universal.drivers.evpn import sh

LOG = logging.getLogger(__name__)


def _iptables_save(ns: str, table: str) -> str | None:
    cmd = [base.IP_BIN, "netns", "exec", ns, base.IPTABLES_SAVE_BIN, "-t", table]
    return sh.try_run(cmd)


def saved_rules(ns: str, table: str) -> str:
    """One table of a namespace's firewall; empty if the namespace is absent."""
    return sys.modules[__package__]._iptables_save(ns, table) or ""


def iptables(*args: str, ns: str | None = None, table: str = "nat") -> str:
    """One `iptables` call, here or inside a namespace.

    `-w`: the xtables lock is host-wide and libvirt may briefly hold it.
    """
    return sh.run(iptables_cmd(*args, ns=ns, table=table))


def iptables_cmd(*args: str, ns: str | None = None, table: str = "nat") -> list:
    argv = [base.IPTABLES_BIN, "-w", "5", "-t", table, *args]
    return [base.IP_BIN, "netns", "exec", ns, *argv] if ns else argv


def ensure_rule(chain: str, *rule: str, ns=None, table="nat", head=False) -> None:
    """Install a rule unless it is already there (`head`: insert at top)."""
    try:
        iptables("-C", chain, *rule, ns=ns, table=table)
    except subprocess.CalledProcessError:
        iptables("-I" if head else "-A", chain, *rule, ns=ns, table=table)


# The last VLAN handed out. Allocation goes on from it, so a released
# number (its `pe<vlan>` name, the ofport OVS keeps for that name, its ct
# zone) comes back only after every other one: the connector's fail-static
# flows still output to a released guest's patch while the RIB is untrusted.
_VLAN_CURSOR_KEY = "#last"


def _vlan_map() -> dict:
    """Port uuid -> local VLAN, as assigned so far; empty when unreadable."""
    try:
        with open(base.VLAN_MAP_PATH) as fl:
            return json.load(fl)
    except (OSError, ValueError):
        return {}


def local_vlan_for_port(port_uuid: object) -> int:
    """Return a stable per-host local VLAN for the port, assigning one.

    Per guest port, not per VNI: evpn_connector rejects two clients sharing
    an ofport, so each guest needs its own patch and VLAN.
    """
    key = str(port_uuid)
    vlan_map = sys.modules[__package__]._vlan_map()
    if key in vlan_map:
        return int(vlan_map[key])
    # OVS is the truth: a lost/unreadable map must not hand out a VLAN (and
    # ct zone) already wired on br-int.
    in_use = _vlans_in_use()
    if in_use is None:
        LOG.warning("evpn: br-int VLANs could not be read, deferring %s", key)
        raise driver_exc.InvalidDataPlaneObjectError(obj={"uuid": key})
    last = int(vlan_map.pop(_VLAN_CURSOR_KEY, 0) or 0)
    used = {int(v) for v in vlan_map.values()} | in_use
    for step in range(1, 4095):
        vlan = (last + step - 1) % 4094 + 1
        if vlan not in used:
            vlan_map[key] = vlan
            vlan_map[_VLAN_CURSOR_KEY] = vlan
            sh.write_atomic(base.VLAN_MAP_PATH, json.dumps(vlan_map, sort_keys=True))
            return vlan
    # Retriable driver error, so it is reported against this resource rather
    # than failing the whole iteration.
    LOG.error(
        "evpn: br-int has no free local VLAN left (4094 guests and NF ports "
        "on this host); %s cannot be wired",
        key,
    )
    raise driver_exc.InvalidDataPlaneObjectError(obj={"uuid": key})


def _vlans_in_use() -> set | None:
    """Every access VLAN a port of this host's OVS carries; None if unread."""
    out = sh.try_run([base.OVSVSCTL_BIN, "--bare", "--columns=tag", "list", "Port"])
    if out is None:
        return None
    return {int(tag) for tag in out.split() if tag.isdigit()}


def lookup_local_vlan(port_uuid: object) -> int | None:
    """Return the port's assigned local VLAN without assigning one, or None."""
    value = sys.modules[__package__]._vlan_map().get(str(port_uuid))
    return int(value) if value is not None else None


def release_local_vlan(port_uuid: object) -> None:
    """Free the port's local VLAN so the number can be reused."""
    vlan_map = sys.modules[__package__]._vlan_map()
    if vlan_map.pop(str(port_uuid), None) is not None:
        sh.write_atomic(base.VLAN_MAP_PATH, json.dumps(vlan_map, sort_keys=True))


vni_ns = evpn_records.vni_ns

nf_port = evpn_records.nf_port


def ensure_vni_ns(vni: int) -> str:
    """Ensure this VNI's namespace exists on the host; return its name."""
    ns = vni_ns(vni)
    if ns not in netns_names():
        sh.ip("netns", "add", ns)
        sh.ns_ip(ns, "link", "set", "lo", "up")
    return ns


def netns_names() -> set:
    """The set of network-namespace names.

    Exact names, not a substring test: ``vni100`` must not match ``vni1000``.
    """
    out = sh.ip("netns", "list")
    return {line.split()[0] for line in out.splitlines() if line.strip()}


def link_in_ns(ns: str, name: str) -> dict | None:
    """This interface as the namespace holds it, or None when it is not there.

    Lets callers skip re-setting the address, which flushes neighbours.
    """
    try:
        out = sh.ns_ip(ns, "-json", "link", "show", name)
        links = json.loads(out)
        first = links[0] if links else None
    except (
        subprocess.CalledProcessError,
        FileNotFoundError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
    ):
        return None
    return first if isinstance(first, dict) else None


def nf_vlan_key(vni: int) -> str:
    """VLAN-map key for this VNI's NF port.

    Own VLAN per VNI: a shared one lets namespaces flood each other via NORMAL.
    """
    return "nf:%d" % vni


# Comment tag on the NF port's forwarding drop.
NF_GUARD_TAG = "evpn-nf-guard"


def nf_guard_rule(vni: int) -> list[str]:
    """The drop of anything the NF port would have the namespace route on.

    Intercepts match the port alone, whatever the address, so a frame
    punted here for someone else would otherwise be forwarded past the
    fabric guard (which sees only the gateway leg) and every group. In
    ``mangle``: ahead of any filter accept, whatever order those land in.
    """
    return ["-i", nf_port(vni), "-m", "comment", "--comment", NF_GUARD_TAG]


def ensure_nf_guard(vni: int) -> None:
    """Let the NF port only reach the namespace itself, never through it."""
    sys.modules[__package__].ensure_rule(
        "FORWARD", *nf_guard_rule(vni), "-j", "DROP", ns=vni_ns(vni), table="mangle"
    )
    # Listeners share the gateway namespace. A spoofed packet that misses
    # the intercept must not reach them through the fabric's gateway leg.
    sys.modules[__package__].ensure_rule(
        "INPUT",
        "-i",
        "gw%d" % vni,
        "-p",
        "tcp",
        "-m",
        "comment",
        "--comment",
        NF_GUARD_TAG,
        "-j",
        "DROP",
        ns=vni_ns(vni),
        table="mangle",
    )


def nf_guarded(ns: str) -> bool | None:
    """Whether this namespace holds its NF drop; None if it cannot be read."""
    saved = sys.modules[__package__]._iptables_save(ns, "mangle")
    if saved is None:
        return None
    forwarding = any(
        line.startswith("-A FORWARD ") and NF_GUARD_TAG in line and "DROP" in line
        for line in saved.splitlines()
    )
    gateway = "-i gw%d " % evpn_records.ns_vni(ns)
    listeners = any(
        line.startswith("-A INPUT ")
        and gateway in line
        and "-p tcp " in line
        and NF_GUARD_TAG in line
        and "-j DROP" in line
        for line in saved.splitlines()
    )
    return forwarding and listeners


def ensure_vni_nf_port(vni: int) -> int:
    """This VNI's port inside its namespace; return its ofport on br-int.

    An OVS internal port moved into the namespace, holding the metadata
    address behind a fixed MAC. Idempotent per command: ``ip link set …
    address`` bounces the link even when unchanged, flushing the neighbours
    other guests programmed.
    """
    if (
        sys.modules[__package__]._NF_PORTS is not None
        and vni in sys.modules[__package__]._NF_PORTS
    ):
        return sys.modules[__package__]._NF_PORTS[vni]
    ns = ensure_vni_ns(vni)
    # Before the port exists: nothing may be routed in from it, ever.
    ensure_nf_guard(vni)
    port = nf_port(vni)
    sh.ovs("--may-exist", "add-br", base.BR_INT)
    # Tagged: an untagged OVS port is a trunk and would receive every
    # tenant's broadcast.
    sh.ovs(
        "--may-exist",
        "add-port",
        base.BR_INT,
        port,
        "--",
        "set",
        "port",
        port,
        "tag=%d" % local_vlan_for_port(nf_vlan_key(vni)),
        "--",
        "set",
        "interface",
        port,
        "type=internal",
        "mtu_request=%d" % base.TRANSPORT_MTU,
    )
    link = sys.modules[__package__].link_in_ns(ns, port)
    if link is None:
        sh.ip("link", "set", port, "netns", ns)
        link = {}
    if (link.get("address") or "").lower() != base.METADATA_MAC.lower():
        sh.ns_ip(ns, "link", "set", port, "address", base.METADATA_MAC)
    if "UP" not in (link.get("flags") or []):
        sh.ns_ip(ns, "link", "set", port, "up")
    sh.run(
        [base.IP_BIN, "netns", "exec", ns, base.IP_BIN, "addr", "replace"]
        + ["%s/32" % base.METADATA_IP, "dev", port]
    )
    ofport = sh.ofport(port)
    if ofport is None:
        # Not assigned yet; retriable on the next iteration.
        raise driver_exc.InvalidDataPlaneObjectError(obj={"port": port})
    if sys.modules[__package__]._NF_PORTS is not None:
        sys.modules[__package__].ensure_metadata_route_rule(ns)
        sys.modules[__package__]._NF_PORTS[vni] = ofport
    return ofport


# Host routes to guests for the responder only. In the main table they would
# also capture replies to guest-opened connections, which then skip ingress
# conntrack and are dropped as invalid.
GUEST_ROUTE_TABLE = "100"


GUEST_ROUTE_RULE_PRIORITY = "100"


def ensure_metadata_route_rule(ns: str) -> None:
    """Send only the responder's own traffic through `GUEST_ROUTE_TABLE`."""
    rules = sh.ns_ip(ns, "rule", "show") or ""
    if "lookup %s" % GUEST_ROUTE_TABLE in rules:
        return
    sh.ns_ip(
        ns,
        "rule",
        "add",
        "from",
        base.METADATA_IP,
        "lookup",
        GUEST_ROUTE_TABLE,
        "priority",
        GUEST_ROUTE_RULE_PRIORITY,
    )


def ensure_guest_neighbour(vni: int, ipv4: str, mac: str) -> None:
    """Teach this VNI's namespace where the guest is.

    Programmed from the CP rather than ARPed: the namespace cannot ARP past
    the OpenFlow pipeline, and a guest cannot poison a static entry.
    """
    ns = vni_ns(vni)
    port = nf_port(vni)
    if (
        sys.modules[__package__]._NF_PORTS is None
        or vni not in sys.modules[__package__]._NF_PORTS
    ):
        sys.modules[__package__].ensure_metadata_route_rule(ns)
    sh.ns_ip(
        ns, "route", "replace", "%s/32" % ipv4, "dev", port, "table", GUEST_ROUTE_TABLE
    )
    sh.ns_ip(ns, "neigh", "replace", ipv4, "lladdr", mac, "dev", port)
