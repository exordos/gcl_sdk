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
import os
import re
import shlex
import subprocess

from gcl_sdk.agents.universal.drivers import evpn_records
from gcl_sdk.agents.universal.drivers.evpn import base
from gcl_sdk.agents.universal.drivers.evpn import flows
from gcl_sdk.agents.universal.drivers.evpn import sh
from gcl_sdk.agents.universal.drivers.evpn.hostns import ns as hostns_ns

LOG = logging.getLogger(__name__)


def _inet_addresses() -> list | None:
    """(ifname, local, prefixlen) of every IPv4 address this host holds, or
    None when it cannot be asked.
    """
    try:
        links = json.loads(sh.ip("-json", "addr", "show"))
        if not isinstance(links, list):
            raise ValueError("expected a list of links")
    except (subprocess.CalledProcessError, FileNotFoundError, ValueError):
        return None
    found = []
    for link in links:
        if not isinstance(link, dict) or not isinstance(link.get("addr_info"), list):
            return None
        for info in link["addr_info"]:
            if not isinstance(info, dict) or info.get("family") not in (
                "inet",
                "inet6",
            ):
                return None
            if info["family"] != "inet":
                continue
            local = info.get("local")
            if not isinstance(local, str):
                return None
            try:
                ipaddress.IPv4Address(local)
            except ValueError:
                return None
            found.append((link.get("ifname"), local, info.get("prefixlen")))
    return found


def host_addresses() -> set | None:
    """Every IPv4 address this host holds, or None when it cannot be asked."""
    found = _inet_addresses()
    if found is None:
        return None
    return {str(local) for _ifname, local, _plen in found}


# Comment tag on egress-guard rules, so the set can be reconciled.
FABRIC_GUARD_TAG = "evpn-fabric-guard"


# Root FORWARD accepts that make the namespace routable.
TRANSFER_FORWARD_TAG = "evpn-transfer-forward"


# Accepts for published addresses. A tag separate from the guard's:
# `guard_key` ignores the target, so shared tags would sweep each other.
PUBLISHED_TAG = "evpn-published"


# Root raw/filter bypass for VXLAN underlay UDP packets so they skip
# conntrack and host INPUT/OUTPUT chains (e.g. libvirt/docker).
VXLAN_FASTPATH_TAG = "evpn-vxlan-fastpath"


def published_addresses() -> list:
    """What this host was last told the installation publishes."""
    try:
        with open(base.PUBLISHED_FILE) as fl:
            return [str(a) for a in json.load(fl)]
    except (OSError, ValueError, TypeError):
        return []


def set_published_addresses(addresses) -> bool:
    """Record them; say whether that changed anything."""
    wanted = sorted({str(a) for a in addresses or []})
    if wanted == published_addresses():
        return False
    sh.write_atomic(base.PUBLISHED_FILE, json.dumps(wanted, indent=1, sort_keys=True))
    return True


def published_spec(entry: str, gw: str) -> list | None:
    """One published entry as the match that lets it through.

    ``ADDRESS`` opens the whole address (a floating IP); ``ADDRESS:PORT``
    opens one TCP service, since a host address alone would expose all of
    ``0.0.0.0`` (sshd included).
    """
    address, _, port = str(entry).strip().rpartition(":")
    if not address:
        address, port = str(entry).strip(), ""
    if not flows.is_cidr(address):
        return None
    spec = ["-i", gw, "-d", address]
    if port:
        if not port.isdigit() or not 0 < int(port) < 65536:
            return None
        spec += ["-p", "tcp", "--dport", port]
    return spec


def ensure_published_reachable(vni: int) -> None:
    """Let this VNI's guests reach the addresses the installation published.

    Installed above the guard's drops; stale grants removed after install.
    """
    ns = hostns_ns.vni_ns(vni)
    gw = "gw%d" % vni
    keys = set()
    for entry in published_addresses():
        spec = published_spec(entry, gw)
        if spec is None:
            continue
        keys.add(guard_key(" ".join(spec)))
        hostns_ns.ensure_rule(
            "FORWARD",
            *spec,
            "-m",
            "comment",
            "--comment",
            PUBLISHED_TAG,
            "-j",
            "ACCEPT",
            ns=ns,
            table="filter",
            head=True,
        )
    _drop_stale_forward(ns, PUBLISHED_TAG, keys, "published grant")


def _tagged_forward(ns: str, tag: str) -> list:
    """The namespace's FORWARD rules carrying ``tag``, as iptables-save says."""
    return [
        line
        for line in hostns_ns.saved_rules(ns, "filter").splitlines()
        if tag in line and line.startswith("-A FORWARD ")
    ]


def _drop_stale_forward(ns: str, tag: str, keys: set, what: str) -> None:
    """Remove ``tag``'s FORWARD rules whose `guard_key` is not in ``keys``."""
    for line in _tagged_forward(ns, tag):
        if guard_key(line) in keys:
            continue
        rule = line[len("-A FORWARD ") :].split()
        cmd = hostns_ns.iptables_cmd("-D", "FORWARD", *rule, ns=ns, table="filter")
        if sh.try_run(cmd) is None:
            LOG.warning("evpn: could not drop a stale %s: %s", what, line)


def vnis_on_host() -> list:
    """The VNIs this host currently holds a namespace for."""
    found = map(evpn_records.ns_vni, hostns_ns.netns_names())
    return sorted(vni for vni in found if vni is not None)


def published_is_installed(vni: int) -> bool:
    """Whether this VNI's namespace lets through everything it should.

    Read live: anything on the host may flush a chain.
    """
    gw = "gw%d" % vni
    specs = [published_spec(entry, gw) for entry in published_addresses()]
    wanted = {guard_key(" ".join(spec)) for spec in specs if spec is not None}
    if not wanted:
        return True
    have = {guard_key(line) for line in _tagged_forward(hostns_ns.vni_ns(vni), PUBLISHED_TAG)}
    return wanted <= have


# Destinations a guest's egress may not reach: all non-globally-routable
# space (decision 6). Deliberately blunt; installation services are reached
# via the `proxy` function (namespace-local traffic, not transit).
INTERNAL_SPACE = (
    "10.0.0.0/8",  # RFC1918
    "172.16.0.0/12",
    "192.168.0.0/16",
    "100.64.0.0/10",  # RFC6598, carrier-grade NAT
    "169.254.0.0/16",  # link-local, which is where the metadata address is
    "127.0.0.0/8",
    "0.0.0.0/8",
    "224.0.0.0/4",  # multicast
    "240.0.0.0/4",  # reserved
)

# Fabric protocols too, for publicly addressed underlays. VXLAN matters
# most: tunnels are classified by `tun_id` alone, so reaching 4789 means
# injecting into any VNI.
FABRIC_PORTS = (("tcp", "179"), ("tcp", "50051"), ("udp", str(base.VXLAN_UDP_PORT)))


_GUARD_DST_RE = re.compile(r"-d (\S+)")


_GUARD_PROTO_RE = re.compile(r"-p (\S+)")


_GUARD_DPORT_RE = re.compile(r"--dport (\S+)")


# Part of the key: an unscoped drop is a different rule and gets replaced.
_GUARD_IN_RE = re.compile(r"-i (\S+)")


def normalized_prefix(value: str) -> str:
    """A prefix as both iptables and this driver spell it, or as it came.

    ``ip route`` prints a bare address, iptables-save a ``/32``; comparing
    raw strings would reinstall the rule every iteration.
    """
    try:
        return str(ipaddress.ip_network(value, strict=False))
    except ValueError:
        return value


def guard_key(text: str) -> tuple:
    """What a guard rule is about: (dst, proto, dport, in-iface).

    iptables-save adds its own match modules, so compare fields, not text.
    """
    dst = _GUARD_DST_RE.search(text)
    proto = _GUARD_PROTO_RE.search(text)
    dport = _GUARD_DPORT_RE.search(text)
    leg = _GUARD_IN_RE.search(text)
    return (
        normalized_prefix(dst.group(1)) if dst else "",
        proto.group(1) if proto else "",
        dport.group(1) if dport else "",
        leg.group(1) if leg else "",
    )


def transfer_net() -> str:
    """The whole range the per-VNI transfer /30s are carved out of.

    Must be guarded: a transfer address belongs to the root namespace, so
    reaching it reaches everything bound to ``0.0.0.0`` on the host. Guarded
    whole so rules do not churn with the VNIs served.
    """
    return "%d.%d.0.0/16" % base.EGRESS_TRANSFER_BASE


def connected_prefixes() -> list[str]:
    """Every network this host is directly attached to, regardless of role.

    Excludes the transfer range (see `transfer_net`). An unreadable snapshot
    aborts reconciliation so existing egress guards remain installed.
    """
    try:
        routes = json.loads(sh.ip("-json", "route", "show", "scope", "link"))
        if not isinstance(routes, list):
            raise ValueError("expected a list of routes, got %s" % type(routes))
    except (subprocess.CalledProcessError, FileNotFoundError, ValueError) as e:
        LOG.error(
            "evpn: cannot read this host's own networks (%s); "
            "preserving the existing egress guard",
            e,
        )
        raise
    transfer = ipaddress.ip_network(transfer_net())
    prefixes = set()
    for route in routes:
        if not isinstance(route, dict):
            raise ValueError("expected a route object")
        dst = route.get("dst")
        if dst == "default":
            continue
        if not dst or not flows.is_cidr(dst):
            raise ValueError("invalid on-link route destination: %r" % dst)
        network = ipaddress.ip_network(dst, strict=False)
        if network.version == transfer.version and network.subnet_of(transfer):
            continue
        prefixes.add(str(network))
    return sorted(prefixes)


def internal_destinations() -> list[str]:
    """`INTERNAL_SPACE`, the transfer range, on-link networks outside it and
    this host's own addresses (a /32 on ``lo``, e.g. a router id, has no
    on-link route, yet is the host's every service).
    """
    connected = connected_prefixes()
    addresses = host_addresses()
    if addresses is None:
        raise RuntimeError("evpn: cannot read host addresses; egress guard unchanged")
    space = [ipaddress.ip_network(p) for p in INTERNAL_SPACE]
    prefixes = list(INTERNAL_SPACE) + [transfer_net()]
    own = ["%s/32" % address for address in sorted(addresses)]
    for prefix in connected + own:
        network = ipaddress.ip_network(prefix, strict=False)
        if any(
            network.version == known.version and network.subnet_of(known)
            for known in space
        ):
            continue
        prefixes.append(prefix)
        # An address on a network already listed is covered by it.
        space.append(network)
    return prefixes


def ensure_transfer_forwarding(vni: int) -> None:
    """Let this VNI's namespace be routed to and from, in the root's chain.

    libvirt puts a blanket REJECT in its FORWARD chains (re-added whenever a
    network is recreated), which cuts the namespace off from e.g. the boot
    API. So both directions are accepted at the head of ``FORWARD``, on
    every reconcile.
    """
    upl = "upl%d" % vni
    for spec in (["-i", upl], ["-o", upl]):
        hostns_ns.ensure_rule(
            "FORWARD",
            *spec,
            "-m",
            "comment",
            "--comment",
            TRANSFER_FORWARD_TAG,
            "-j",
            "ACCEPT",
            table="filter",
            head=True,
        )


def ensure_fabric_guard(vni: int) -> None:
    """Keep this VNI's guests out of the transport their overlay rides on.

    Drops `internal_destinations` in the egress namespace's FORWARD chain
    (the proxy/responder use OUTPUT, so they are unaffected). Decision 6 in
    exordos_core's docs/network/realm-connectivity-sdn.md. Drops match only
    the guests' leg, with ESTABLISHED accepted above them: FIP ingress and
    its replies cross this chain too. Install before remove.
    """
    ns = hostns_ns.vni_ns(vni)
    gw = "gw%d" % vni
    wanted, keys = [], set()
    established = [
        "-m",
        "conntrack",
        "--ctstate",
        "ESTABLISHED,RELATED",
        "-m",
        "comment",
        "--comment",
        FABRIC_GUARD_TAG,
        "-j",
        "ACCEPT",
    ]
    for prefix in internal_destinations():
        wanted.append(["-i", gw, "-d", prefix])
    for proto, port in FABRIC_PORTS:
        wanted.append(["-i", gw, "-p", proto, "--dport", port])
    for spec in wanted:
        keys.add(guard_key(" ".join(spec)))
        rule = spec + ["-m", "comment", "--comment", FABRIC_GUARD_TAG, "-j", "DROP"]
        hostns_ns.ensure_rule("FORWARD", *rule, ns=ns, table="filter", head=True)
    # Each head-insert lands above the previous: published grants above the
    # drops, then ESTABLISHED above all.
    ensure_published_reachable(vni)
    keys.add(guard_key(" ".join(established[:4])))
    hostns_ns.ensure_rule("FORWARD", *established, ns=ns, table="filter", head=True)
    # Stale rules go only after the current ones are in place.
    _drop_stale_forward(ns, FABRIC_GUARD_TAG, keys, "egress guard")
    ensure_flat_policy(vni)


FLAT_CHAIN = "EVPN-FLAT"


def normalize_egress_policy(flat_prefixes, protected_prefixes) -> dict:
    policy = {}
    for key, values in (
        ("flat_prefixes", flat_prefixes),
        ("protected_prefixes", protected_prefixes),
    ):
        prefixes = [ipaddress.IPv4Network(str(value), strict=False) for value in values]
        policy[key] = sorted({str(prefix) for prefix in prefixes})
    return policy


def egress_policy() -> dict | None:
    try:
        with open(base.EGRESS_POLICY_FILE) as stream:
            value = json.load(stream)
    except FileNotFoundError:
        return None
    return normalize_egress_policy(value["flat_prefixes"], value["protected_prefixes"])


def set_egress_policy(flat_prefixes, protected_prefixes) -> None:
    policy = normalize_egress_policy(flat_prefixes, protected_prefixes)
    sh.write_if_changed(base.EGRESS_POLICY_FILE, json.dumps(policy, sort_keys=True))


def _flat_specs(vni: int) -> list[list[str]] | None:
    policy = egress_policy()
    if policy is None:
        return None
    addresses = host_addresses()
    if addresses is None:
        raise RuntimeError("evpn: cannot read host addresses; flat policy unchanged")
    specs = [["-m", "conntrack", "--ctstate", "RELATED,ESTABLISHED", "--ctdir", "REPLY", "-j", "RETURN"]]
    # Explicit operator publications can expose a service on a protected host.
    for entry in published_addresses():
        spec = published_spec(entry, "gw%d" % vni)
        if spec is not None:
            specs.append([*spec, "-j", "ACCEPT"])
    protected = set(policy["protected_prefixes"])
    protected.update("%s/32" % address for address in addresses)
    protected.update((transfer_net(), *INTERNAL_SPACE[4:]))
    protected = {
        str(prefix)
        for prefix in ipaddress.collapse_addresses(
            ipaddress.IPv4Network(prefix) for prefix in protected
        )
    }
    specs.extend(["-d", prefix, "-j", "DROP"] for prefix in sorted(protected))
    specs.extend(
        ["-p", proto, "--dport", port, "-j", "DROP"] for proto, port in FABRIC_PORTS
    )
    specs.extend(["-d", prefix, "-j", "ACCEPT"] for prefix in policy["flat_prefixes"])
    specs.extend(["-d", prefix, "-j", "DROP"] for prefix in internal_destinations())
    specs.append(["-j", "RETURN"])
    return specs


def _flat_rule_key(rule: str) -> tuple:
    tokens = shlex.split(rule)
    if tokens[:1] == ["-A"]:
        tokens = tokens[2:]
    normalized = []
    while tokens:
        token = tokens.pop(0)
        if token == "-m" and tokens and tokens[0] in ("tcp", "udp"):
            tokens.pop(0)
            continue
        normalized.append(token)
        if token == "-d":
            normalized.append(normalized_prefix(tokens.pop(0)))
        elif token == "--ctstate":
            normalized.append(",".join(sorted(tokens.pop(0).split(","))))
    # iptables-save canonicalizes destination before interface, regardless
    # of their order in the input. Compare these selectors by meaning.
    selectors = []
    for option in ("-d", "-i"):
        if option in normalized:
            index = normalized.index(option)
            selectors.extend(normalized[index : index + 2])
            del normalized[index : index + 2]
    return tuple(selectors + normalized)


def _flat_is_installed(vni: int, specs: list[list[str]], saved: str) -> bool:
    rules = [
        line for line in saved.splitlines() if line.startswith("-A %s " % FLAT_CHAIN)
    ]
    jump = "-A FORWARD -i gw%d -j %s" % (vni, FLAT_CHAIN)
    forward = [line for line in saved.splitlines() if line.startswith("-A FORWARD ")]
    return bool(forward and forward[0] == jump) and (
        [_flat_rule_key(rule) for rule in rules]
        == [_flat_rule_key(" ".join(spec)) for spec in specs]
    )


def flat_policy_is_installed(vni: int) -> bool:
    specs = _flat_specs(vni)
    return specs is None or _flat_is_installed(
        vni, specs, hostns_ns.saved_rules(hostns_ns.vni_ns(vni), "filter")
    )


def ensure_flat_policy(vni: int) -> None:
    """Atomically replace the policy before the conservative egress guard."""
    specs = _flat_specs(vni)
    if specs is None:
        return
    ns = hostns_ns.vni_ns(vni)
    saved = hostns_ns.saved_rules(ns, "filter")
    if _flat_is_installed(vni, specs, saved):
        return
    lines = ["*filter", ":%s - [0:0]" % FLAT_CHAIN, "-F %s" % FLAT_CHAIN]
    lines.extend("-A %s %s" % (FLAT_CHAIN, " ".join(spec)) for spec in specs)
    # Reattach at the head in the same transaction, including after a guard repair.
    jump = "-A FORWARD -i gw%d -j %s" % (vni, FLAT_CHAIN)
    lines.extend(
        line.replace("-A FORWARD ", "-D FORWARD ", 1)
        for line in saved.splitlines()
        if line == jump
    )
    lines.extend(["-I FORWARD 1 -i gw%d -j %s" % (vni, FLAT_CHAIN), "COMMIT"])
    path = os.path.join(base.EGRESS_RECORDS_DIR, str(vni), "guard.rules")
    sh.write_atomic(path, "\n".join(lines) + "\n")
    try:
        sh.ns_run(ns, base.IPTABLES_RESTORE_BIN, "-w", "5", "--noflush", path)
    finally:
        sh.remove(path)


_UPL_RE = re.compile(r"-[io] upl(\d+)\b")


def forwarded_vnis() -> set | None:
    """VNIs the root chain currently routes both to and from.

    One read per host. ``None`` when unreadable (never reported as drift);
    a VNI counts only with both legs.
    """
    saved = sh.try_run([base.IPTABLES_SAVE_BIN, "-t", "filter"])
    if saved is None:
        return None
    legs: dict = {}
    for line in saved.splitlines():
        if not line.startswith("-A FORWARD ") or TRANSFER_FORWARD_TAG not in line:
            continue
        found = _UPL_RE.search(line)
        if found:
            legs.setdefault(int(found.group(1)), set()).add(line.split()[2])
    return {vni for vni, seen in legs.items() if seen == {"-i", "-o"}}


_FASTPATH_ADDR_RE = re.compile(r"-(?:s|d) (\d+\.\d+\.\d+\.\d+)(?:/32)?\b")
_FASTPATH_DPORT_RE = re.compile(r"--dport (\d+)\b")


def _vxlan_fastpath_rules(source_ip: str) -> list[tuple[str, str, list[str]]]:
    """Root raw NOTRACK + filter ACCEPT rules for this host's VXLAN VTEP."""
    port = str(base.VXLAN_UDP_PORT)
    comment = ["-m", "comment", "--comment", VXLAN_FASTPATH_TAG]
    return [
        (
            "raw",
            "PREROUTING",
            ["-d", source_ip, "-p", "udp", "--dport", port, *comment, "-j", "NOTRACK"],
        ),
        (
            "raw",
            "OUTPUT",
            ["-s", source_ip, "-p", "udp", "--dport", port, *comment, "-j", "NOTRACK"],
        ),
        (
            "filter",
            "INPUT",
            ["-d", source_ip, "-p", "udp", "--dport", port, *comment, "-j", "ACCEPT"],
        ),
        (
            "filter",
            "OUTPUT",
            ["-s", source_ip, "-p", "udp", "--dport", port, *comment, "-j", "ACCEPT"],
        ),
    ]


def _drop_stale_vxlan_fastpath(keep_ip: str | None) -> None:
    """Remove tagged VXLAN fast-path rules not matching ``keep_ip``/port."""
    port = str(base.VXLAN_UDP_PORT)
    for table in ("raw", "filter"):
        saved = sh.try_run([base.IPTABLES_SAVE_BIN, "-t", table])
        if not saved:
            continue
        for line in saved.splitlines():
            if not line.startswith("-A ") or VXLAN_FASTPATH_TAG not in line:
                continue
            addr = _FASTPATH_ADDR_RE.search(line)
            dport = _FASTPATH_DPORT_RE.search(line)
            if (
                keep_ip is not None
                and addr
                and dport
                and addr.group(1) == keep_ip
                and dport.group(1) == port
            ):
                continue
            parts = line[len("-A ") :].split()
            sh.try_run(hostns_ns.iptables_cmd("-D", *parts, table=table))


def ensure_vxlan_fastpath(source_ip: str) -> None:
    """Keep VXLAN underlay UDP packets off root conntrack and INPUT/OUTPUT chains.

    Scoped to the host's VTEP address and VXLAN UDP port. Installed at the
    head of each chain (above libvirt/docker jumps), then stale rules from a
    previous source IP are removed.
    """
    for table, chain, rule in _vxlan_fastpath_rules(source_ip):
        hostns_ns.ensure_rule(chain, *rule, table=table, head=True)
    _drop_stale_vxlan_fastpath(keep_ip=source_ip)


def delete_vxlan_fastpath() -> None:
    """Remove all VXLAN fast-path rules on host teardown (best-effort)."""
    _drop_stale_vxlan_fastpath(keep_ip=None)


def vxlan_fastpath_ips() -> set[str] | None:
    """VTEP IPs holding all four VXLAN fast-path rules, or None if unreadable."""
    raw = sh.try_run([base.IPTABLES_SAVE_BIN, "-t", "raw"])
    flt = sh.try_run([base.IPTABLES_SAVE_BIN, "-t", "filter"])
    if raw is None or flt is None:
        return None
    port = str(base.VXLAN_UDP_PORT)
    seen: dict[str, set[tuple[str, str]]] = {}
    for table, saved in (("raw", raw), ("filter", flt)):
        for line in saved.splitlines():
            if not line.startswith("-A ") or VXLAN_FASTPATH_TAG not in line:
                continue
            dport = _FASTPATH_DPORT_RE.search(line)
            if not dport or dport.group(1) != port:
                continue
            chain = line.split()[1]
            if (
                table == "raw"
                and chain == "PREROUTING"
                and ("-j NOTRACK" in line or "-j CT --notrack" in line)
            ):
                m = re.search(r"-d (\d+\.\d+\.\d+\.\d+)(?:/32)?\b", line)
            elif (
                table == "raw"
                and chain == "OUTPUT"
                and ("-j NOTRACK" in line or "-j CT --notrack" in line)
            ):
                m = re.search(r"-s (\d+\.\d+\.\d+\.\d+)(?:/32)?\b", line)
            elif table == "filter" and chain == "INPUT" and "-j ACCEPT" in line:
                m = re.search(r"-d (\d+\.\d+\.\d+\.\d+)(?:/32)?\b", line)
            elif table == "filter" and chain == "OUTPUT" and "-j ACCEPT" in line:
                m = re.search(r"-s (\d+\.\d+\.\d+\.\d+)(?:/32)?\b", line)
            else:
                continue
            if m:
                seen.setdefault(m.group(1), set()).add((table, chain))
    required = {
        ("raw", "PREROUTING"),
        ("raw", "OUTPUT"),
        ("filter", "INPUT"),
        ("filter", "OUTPUT"),
    }
    return {ip for ip, rules in seen.items() if rules >= required}
