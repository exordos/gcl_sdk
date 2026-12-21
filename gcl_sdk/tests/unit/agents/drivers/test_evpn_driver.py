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
import os
import pathlib
import stat
import subprocess
from unittest import mock
import uuid as sys_uuid

import pytest

from gcl_sdk.agents.universal.drivers import evpn_nf
from gcl_sdk.agents.universal.drivers import evpn_proxy
from gcl_sdk.agents.universal.drivers import evpn_records
from gcl_sdk.agents.universal.drivers import exceptions as driver_exc
from gcl_sdk.agents.universal.drivers.evpn import base
from gcl_sdk.agents.universal.drivers.evpn import fabric
from gcl_sdk.agents.universal.drivers.evpn import flows as evpn_flows
from gcl_sdk.agents.universal.drivers.evpn import hostns
from gcl_sdk.agents.universal.drivers.evpn import nf
from gcl_sdk.agents.universal.drivers.evpn import sh
from gcl_sdk.agents.universal.drivers.evpn import state


def _dp(**facts):
    """A snapshot of the host: these facts, every other one unknown."""
    if facts.get("cookies") is not None:
        facts["cookies"] = {
            int(cookie, 16) if isinstance(cookie, str) else cookie
            for cookie in facts["cookies"]
        }
    return {**state.dp_defaults(), **facts}


def test_revoked_rules_build_membership_set_once(dirs):
    previous = [{"proto": "tcp", "port": port} for port in range(80, 84)]
    pathlib.Path(base.SG_RULES_PATH).write_text(
        json.dumps({"guest": evpn_flows._canonical_rules(previous)})
    )
    with (
        mock.patch.object(evpn_flows, "set", wraps=set, create=True) as sets,
        mock.patch.object(sh, "appctl"),
    ):
        evpn_flows.cut_revoked_sessions("guest", 42, previous[:1], "10.42.0.7")
        sets.assert_called_once()


def test_cookie_lookup_uses_numeric_set_without_scanning(monkeypatch):
    class Cookies(set):
        def __iter__(self):
            raise AssertionError("cookie lookup scanned all flows")

    monkeypatch.setattr(state, "_DP_SNAPSHOT", {**_dp(), "cookies": Cookies({42})})
    assert state.has_cookie("0x000000000000002a")
    assert not state.has_cookie("0x000000000000002b")
    monkeypatch.setattr(state, "_DP_SNAPSHOT", _dp(cookies=None))
    assert state.has_cookie("0x2a")


@pytest.fixture
def dirs(monkeypatch, tmp_path):
    monkeypatch.setattr(base, "CLIENT_CONF_DIR", str(tmp_path / "vm_conf"))
    monkeypatch.setattr(base, "NF_RECORDS_DIR", str(tmp_path / "nf"))
    monkeypatch.setattr(base, "EGRESS_RECORDS_DIR", str(tmp_path / "egress"))
    monkeypatch.setattr(base, "GOBGP_CONF_FILE", str(tmp_path / "gobgp.conf"))
    monkeypatch.setattr(base, "GOBGP_PARTS_DIR", str(tmp_path / "gobgp.d"))
    monkeypatch.setattr(base, "GOBGP_UNIT_PATH", str(tmp_path / "gobgpd.service"))
    monkeypatch.setattr(fabric, "_GOBGP_UNIT_PENDING", False)
    monkeypatch.setattr(fabric, "gobgp_api_ready", lambda: True)
    pathlib.Path(base.GOBGP_UNIT_PATH).write_text(fabric.render_gobgp_unit())
    monkeypatch.setattr(base, "VLAN_MAP_PATH", str(tmp_path / "vlan_map.json"))
    monkeypatch.setattr(base, "FLOW_BUNDLE_FILE", str(tmp_path / "flow_bundle.tmp"))
    monkeypatch.setattr(base, "PUBLISHED_FILE", str(tmp_path / "published.json"))
    monkeypatch.setattr(base, "SG_RULES_PATH", str(tmp_path / "sg_rules.json"))
    monkeypatch.setattr(base, "NF_UNIT_PATH", str(tmp_path / "nf.service"))
    monkeypatch.setattr(
        base, "CONNECTOR_CONF_FILE", str(tmp_path / "evpn_connector.cfg")
    )
    monkeypatch.setattr(base, "CONNECTOR_RUN_DIR", str(tmp_path / "run_evpn"))
    # An empty snapshot, so a check that finds no fact of its own never
    # reaches out to the machine running the tests — and never reports
    # missing what it could not read there.
    monkeypatch.setattr(state, "_DP_SNAPSHOT", state.dp_defaults())
    monkeypatch.setattr(nf, "_RESPONDER_READY", None)
    monkeypatch.setattr(nf, "_RESPONDER_UNIT_PENDING", False)
    # The egress guard is asserted once per VNI per iteration; a test is an
    # iteration of its own.
    hostns._GUARDED_VNIS.clear()
    return tmp_path


def _two_bridge_run(guest_port="vethg", patch_ofport="1001", calls=None, bundles=None):
    """A _run mock aware of the two-bridge calls: guest name lookup on
    br-int vs the VNI patch ofport on the evpn bridge.

    ``bundles`` collects the lines of each flow bundle as it is submitted:
    they all pass through one scratch file, so a caller reading that file
    afterwards would only ever see the last one.
    """

    def run(cmd):
        if calls is not None:
            calls.append(cmd)
        if cmd[:3] in (
            [base.IP_BIN, "-json", "route"],
            [base.IP_BIN, "-json", "addr"],
        ):
            return "[]"
        if "netns" in cmd and "exec" in cmd and "rule" in cmd and "show" in cmd:
            return ""  # a fresh namespace has only the three default rules
        if "-json" in cmd and "link" in cmd and cmd[-1].startswith("gw"):
            return json.dumps([{"ifname": cmd[-1], "flags": ["UP"]}])
        if "netns" in cmd and "exec" in cmd and "show" in cmd:
            # A freshly created port is in the root namespace, so asking the
            # VNI's namespace about it fails — which is what makes the
            # driver move it there.
            raise subprocess.CalledProcessError(1, cmd)
        if bundles is not None and "bundle" in cmd:
            with open(cmd[-1]) as fl:
                bundles.append(fl.read().splitlines())
        if "find" in cmd and "Interface" in cmd:
            return guest_port + "\n"  # guest plugged into br-int
        if "get" in cmd and "interface" in cmd and cmd[-1] == "ofport":
            return patch_ofport + "\n"  # pe<vni> ofport on the evpn bridge
        return ""  # add-br / add-port / set port tag

    return run


def test_a_lost_vlan_map_hands_out_no_vlan_ovs_holds(dirs):
    """The map is the agent's memory, OVS is the fact. A map lost or zeroed
    by a power cut read as empty, and numbering from 1 again gave a new
    guest the VLAN -- and the ct zone -- of a guest already wired."""

    def run(cmd):
        if cmd[-2:] == ["list", "Port"]:
            return "1\n\n2\n\n\n4\n"  # untagged ports print nothing
        return ""

    with open(base.VLAN_MAP_PATH, "w") as fl:
        fl.write("\0" * 32)  # what a rename without a sync leaves behind
    with mock.patch.object(sh, "run", side_effect=run):
        first = hostns.local_vlan_for_port("a")
        second = hostns.local_vlan_for_port("b")
    assert (first, second) == (3, 5)

    # An OVS that cannot be asked is not an empty one: nothing is handed out.
    def broken(cmd):
        raise subprocess.CalledProcessError(1, cmd)

    with mock.patch.object(sh, "run", side_effect=broken):
        with pytest.raises(driver_exc.InvalidDataPlaneObjectError):
            hostns.local_vlan_for_port("c")
    assert hostns.lookup_local_vlan("c") is None


def test_a_released_vlan_is_the_last_one_handed_out_again(dirs):
    """A guest's patch is named after its VLAN, and OVS gives a name back the
    ofport it had. While the fabric is in fail-static, the connector keeps
    the gone guest's flows, still outputting to that ofport: the next guest
    to get the number received the old one's traffic."""
    with mock.patch.object(sh, "run", side_effect=lambda cmd: ""):
        first = hostns.local_vlan_for_port("a")
        second = hostns.local_vlan_for_port("b")
        hostns.release_local_vlan("a")
        third = hostns.local_vlan_for_port("c")
        assert third not in (first, second)
        # ... and only after every other number was taken does it come back
        with open(base.VLAN_MAP_PATH) as fl:
            vlan_map = json.load(fl)
        vlan_map.update({"x%d" % v: v for v in range(third + 1, 4095)})
        with open(base.VLAN_MAP_PATH, "w") as fl:
            json.dump(vlan_map, fl)
        assert hostns.local_vlan_for_port("d") == first
    assert hostns.lookup_local_vlan("b") == second


def test_state_files_are_synced_before_the_rename(dirs):
    path = str(dirs / "state.json")
    synced = []
    real_fsync = os.fsync

    def fsync(fd):
        synced.append(os.path.exists(path))
        real_fsync(fd)

    with mock.patch.object(os, "fsync", side_effect=fsync):
        sh.write_atomic(path, "{}")
    assert synced == [False]
    with open(path) as fl:
        assert fl.read() == "{}"


_ID = {"direction": "ingress", "proto": "any", "remote_identity": None}


@pytest.mark.parametrize(
    "rule,expected",
    [
        pytest.param({"proto": "tcp", "port": 22}, "tcp,tp_dst=22", id="tcp-port"),
        pytest.param({"proto": "icmp"}, "icmp", id="icmp"),
        pytest.param({"proto": "any"}, "ip", id="any"),
        pytest.param(
            {"proto": "any", "remote": "10.0.0.0/24"},
            "ip,nw_dst=10.0.0.0/24",
            id="remote",
        ),
        # `remote` is the far end: the destination of an egress rule, the
        # source of an ingress one.
        pytest.param(
            {"direction": "egress", "proto": "tcp", "remote": "10.0.0.0/24"},
            "tcp,nw_dst=10.0.0.0/24",
            id="remote-egress",
        ),
        pytest.param(
            {"direction": "ingress", "proto": "tcp", "remote": "10.0.0.0/24"},
            "tcp,nw_src=10.0.0.0/24",
            id="remote-ingress",
        ),
        # A port only applies to tcp/udp; unknown protos grant nothing.
        pytest.param({"proto": "icmp", "port": 22}, "icmp", id="icmp-ignores-port"),
        pytest.param({"proto": "sctp"}, None, id="unknown-proto"),
        # ovs-ofctl refuses `ip,nw_dst=<v6>` and with it the whole bundle.
        pytest.param(
            {"direction": "egress", "proto": "any", "remote": "2001:db8::/32"},
            None,
            id="v6-egress",
        ),
        pytest.param(
            {"direction": "ingress", "proto": "any", "remote": "2001:db8::/32"},
            None,
            id="v6-ingress",
        ),
        # The value lands in a flow spec, where a comma starts another field.
        pytest.param(
            {
                "direction": "egress",
                "proto": "tcp",
                "remote": "10.0.0.0/8,actions=NORMAL",
            },
            None,
            id="forged-remote",
        ),
        # The mark is the sender's: "from that group" is answerable, "to that
        # group" is not, and grants nothing rather than everything.
        pytest.param(
            {
                "direction": "ingress",
                "proto": "tcp",
                "port": 5432,
                "remote_identity": 42,
            },
            "tcp,pkt_mark=42/42,tp_dst=5432",
            id="identity-ingress",
        ),
        pytest.param(
            {"direction": "egress", "proto": "tcp", "remote_identity": 42},
            None,
            id="identity-egress",
        ),
        pytest.param(dict(_ID, remote_identity=0), None, id="identity-0"),
        pytest.param(dict(_ID, remote_identity=70000), None, id="identity-too-big"),
        pytest.param(dict(_ID, remote_identity="web"), None, id="identity-name"),
        pytest.param(dict(_ID, remote_identity="x"), None, id="identity-letter"),
    ],
)
def test_compile_sg_match(rule, expected):
    assert evpn_flows.compile_sg_match(rule) == expected


@pytest.mark.parametrize(
    ("directory_mode", "directory_uid", "endpoint_mode", "endpoint_uid", "ready"),
    [
        (0o700, 0, stat.S_IFSOCK | 0o700, 0, True),
        (0o755, 0, stat.S_IFSOCK | 0o700, 0, False),
        (0o700, 1000, stat.S_IFSOCK | 0o700, 0, False),
        (0o700, 0, stat.S_IFSOCK | 0o777, 0, False),
        (0o700, 0, stat.S_IFSOCK | 0o700, 1000, False),
        (0o700, 0, stat.S_IFREG | 0o600, 0, False),
        (0o700, 0, stat.S_IFLNK | 0o700, 0, False),
    ],
)
def test_gobgp_api_requires_a_private_root_socket(
    directory_mode, directory_uid, endpoint_mode, endpoint_uid, ready
):
    directory = os.stat_result(
        (stat.S_IFDIR | directory_mode, 0, 0, 1, directory_uid, 0, 0, 0, 0, 0)
    )
    endpoint = os.stat_result((endpoint_mode, 0, 0, 1, endpoint_uid, 0, 0, 0, 0, 0))
    with mock.patch.object(os, "lstat", side_effect=[directory, endpoint]):
        assert fabric.gobgp_api_ready() is ready


def test_unreadable_gobgp_socket_state_is_unknown():
    with mock.patch.object(os, "lstat", side_effect=PermissionError):
        with pytest.raises(PermissionError):
            fabric.gobgp_api_ready()


def test_nf_unit_takes_no_tenant_configuration():
    """No network's settings may reach the daemon's command line: it is
    shared by every guest on the hypervisor, and it is written as root. The
    unit is therefore the same text everywhere — which also means editing a
    function never restarts it."""
    unit = nf.render_nf_unit()
    assert "--records-dir" in unit
    assert "--forwarder" not in unit and "--proxy-forward" not in unit
    assert "--no-dhcp" not in unit and "--no-dns" not in unit
    assert unit == nf.render_nf_unit()


def test_service_states_survive_a_nonzero_exit(dirs):
    """`systemctl is-active` exits non-zero as soon as one unit is down —
    the states are still on stdout, and losing them would make every check
    blind."""
    err = subprocess.CalledProcessError(3, "systemctl", output=b"active\nfailed\n")
    with mock.patch.object(sh, "run", side_effect=err):
        assert state.service_states(("a", "b")) == {"a": "active", "b": "failed"}
    # a truncated answer says nothing about any particular unit
    with mock.patch.object(sh, "run", side_effect=lambda c: "active\n"):
        assert state.service_states(("a", "b")) is None
    with mock.patch.object(sh, "run", side_effect=FileNotFoundError):
        assert state.service_states(("a",)) is None


def test_egress_transfer_is_deterministic_30():
    cidr, root, ns = hostns.egress_transfer(10000)
    assert cidr.endswith("/30")
    octets = cidr.split("/")[0].rsplit(".", 1)
    assert root == "%s.%d" % (octets[0], int(octets[1]) + 1)
    assert ns == "%s.%d" % (octets[0], int(octets[1]) + 2)
    # distinct VNIs never share a transfer net
    assert hostns.egress_transfer(10001)[0] != cidr


def test_fip_nat_programs_dnat_and_snat_inside_the_vrf():
    # A floating IP compiles to 1:1 NAT in the guest's own egress namespace —
    # the only place its private address is routable — plus a host route that
    # gets inbound traffic there (SDN CP API §7).
    calls = []
    with mock.patch.object(sh, "run", side_effect=lambda c: calls.append(c) or ""):
        hostns.ensure_fip_nat(
            "10.100.0.10", [{"public": "203.0.113.7"}], "evpn-fip-p1", 10000
        )
    joined = [" ".join(str(x) for x in c) for c in calls]
    assert any("route replace 203.0.113.7/32 via" in j for j in joined)
    dnat = [j for j in joined if "DNAT" in j]
    snat = [j for j in joined if "SNAT" in j]
    assert dnat and "netns exec vni10000" in dnat[0]
    assert "-d 203.0.113.7" in dnat[0] and "--to-destination 10.100.0.10" in dnat[0]
    assert snat and "netns exec vni10000" in snat[0]
    assert "-s 10.100.0.10" in snat[0] and "--to-source 203.0.113.7" in snat[0]
    # Inserted, not appended: the namespace's blanket masquerade comes after.
    assert "-I POSTROUTING" in snat[0]
    assert all("evpn-fip-p1" in j for j in dnat + snat)


def test_fip_nat_reapplied_unchanged_touches_nothing():
    """Applying a port runs this every time, and everything else about a port
    changes for reasons a floating address knows nothing about — a group
    edited, a rule added. Rebuilding the mapping drops the DNAT and puts it
    back milliseconds later, so an inbound connection arriving in that window
    finds nobody, and the address is announced again for no reason."""
    saved = (
        "-A PREROUTING -d 203.0.113.7/32 -m comment --comment evpn-fip-p1 "
        "-j DNAT --to-destination 10.100.0.10\n"
        "-A POSTROUTING -s 10.100.0.10/32 -m comment --comment evpn-fip-p1 "
        "-j SNAT --to-source 203.0.113.7\n"
    )
    calls = []
    with (
        mock.patch.object(hostns, "fip_rules", return_value=saved),
        mock.patch.object(sh, "run", side_effect=lambda c: calls.append(c) or ""),
        mock.patch.object(hostns, "announce_fip") as announce,
    ):
        hostns.ensure_fip_nat(
            "10.100.0.10", [{"public": "203.0.113.7"}], "evpn-fip-p1", 10000
        )
    joined = [" ".join(str(x) for x in c) for c in calls]
    assert not any("iptables" in j for j in joined)
    announce.assert_not_called()
    # Only the root half, which is re-asserted in place.
    assert any("route replace 203.0.113.7/32 via" in j for j in joined)

    # A different address is a different mapping, and is programmed.
    calls = []
    with (
        mock.patch.object(hostns, "fip_rules", return_value=saved),
        mock.patch.object(sh, "run", side_effect=lambda c: calls.append(c) or ""),
    ):
        hostns.ensure_fip_nat(
            "10.100.0.10", [{"public": "203.0.113.8"}], "evpn-fip-p1", 10000
        )
    joined = [" ".join(str(x) for x in c) for c in calls]
    assert any(
        "--to-destination 10.100.0.10" in j and "203.0.113.8" in j for j in joined
    )


def test_a_gone_egress_takes_its_floating_answers_with_it(dirs):
    """The kernel drops the transfer routes with the links, and those routes
    are how a VNI's floating addresses are found: released first."""
    _, _, tr_ns = hostns.egress_transfer(9200)
    calls = []

    def run(cmd):
        calls.append(cmd)
        if cmd[1:4] == ["route", "show", "via"]:
            return "198.51.100.50 via %s dev upl9200\n" % tr_ns
        if cmd[1:4] == ["neigh", "show", "proxy"]:
            return "198.51.100.50 dev eth0 proxy\n"
        return ""

    with mock.patch.object(sh, "run", side_effect=run):
        hostns.gc_vni_egress(9200)

    arp = [base.IP_BIN, "neigh", "del", "proxy", "198.51.100.50", "dev", "eth0"]
    links = [c for c in calls if c[:3] == [base.IP_BIN, "link", "del"]]
    assert arp in calls and links
    assert calls.index(arp) < calls.index(links[0])


def test_fip_nat_without_addresses_touches_nothing():
    calls = []
    with mock.patch.object(sh, "run", side_effect=lambda c: calls.append(c) or ""):
        hostns.ensure_fip_nat("10.100.0.10", [], "evpn-fip-p2", 10000)
    joined = [" ".join(str(x) for x in c) for c in calls]
    assert not any("DNAT" in j or "SNAT" in j for j in joined)


def _fip_host(saved, routes):
    calls = []

    def run(cmd):
        calls.append(cmd)
        if "iptables-save" in " ".join(cmd):
            return saved
        if cmd[:3] == ["ip", "route", "show"] and "via" in cmd:
            return routes
        return ""

    return calls, run


def test_fip_delete_removes_the_rules_and_the_host_route():
    saved = (
        "-A PREROUTING -d 203.0.113.7/32 -m comment --comment evpn-fip-p1 "
        "-j DNAT --to-destination 10.100.0.10\n"
        "-A POSTROUTING -s 10.100.0.10/32 -m comment --comment evpn-fip-p1 "
        "-j SNAT --to-source 203.0.113.7\n"
        "-A POSTROUTING -o upl10000-ns -j MASQUERADE\n"
    )
    _, _, tr_ns = hostns.egress_transfer(10000)
    # What iproute prints for a host route: no /32.
    calls, run = _fip_host(saved, "203.0.113.7 dev upl10000 \n")
    after_delete = saved.split("\n")[2] + "\n"
    rules = iter([saved, after_delete])

    with (
        mock.patch.object(sh, "run", side_effect=run),
        mock.patch.object(hostns, "fip_rules", side_effect=lambda vni: next(rules)),
        mock.patch.object(hostns, "delete_fip_arp") as arp,
    ):
        hostns.delete_fip_rules("evpn-fip-p1", 10000)
    joined = [" ".join(str(x) for x in c) for c in calls]
    assert any("route del 203.0.113.7/32 via %s" % tr_ns in j for j in joined)
    arp.assert_called_once_with("203.0.113.7")
    deletes = [j for j in joined if "-D " in j]
    assert len(deletes) == 2
    # The namespace's own masquerade is not ours to remove.
    assert not any("MASQUERADE" in j for j in deletes)


def test_an_address_another_guest_took_over_is_left_to_it():
    """A floating address moved to another guest of the same VNI on this
    host: the old port's delete must not take the new one's route and ARP
    answer with it — nor anyone else's in the VNI."""
    remaining = (
        "-A PREROUTING -d 203.0.113.7/32 -m comment --comment evpn-fip-p2 "
        "-j DNAT --to-destination 10.100.0.20\n"
        "-A PREROUTING -d 203.0.113.9/32 -m comment --comment evpn-fip-p3 "
        "-j DNAT --to-destination 10.100.0.30\n"
    )
    before = (
        "-A PREROUTING -d 203.0.113.7/32 -m comment --comment evpn-fip-p1 "
        "-j DNAT --to-destination 10.100.0.10\n" + remaining
    )
    rules = iter([before, remaining])
    calls, run = _fip_host(
        before, "203.0.113.7 dev upl10000 \n203.0.113.9 dev upl10000 \n"
    )
    with (
        mock.patch.object(sh, "run", side_effect=run),
        mock.patch.object(hostns, "fip_rules", side_effect=lambda vni: next(rules)),
        mock.patch.object(hostns, "delete_fip_arp") as arp,
    ):
        hostns.delete_fip_rules("evpn-fip-p1", 10000)
    joined = [" ".join(str(x) for x in c) for c in calls]
    assert any("-D PREROUTING" in j and "evpn-fip-p1" in j for j in joined)
    assert not any("route del" in j for j in joined)
    arp.assert_not_called()


def test_a_lost_arp_answer_is_put_back_by_the_next_apply():
    """The snapshot reports a missing answer; the apply that follows has to
    restore it even though the NAT is unchanged, or the port is found
    missing and recreated on every pass."""
    saved = (
        "-A PREROUTING -d 203.0.113.7/32 -m comment --comment evpn-fip-p1 "
        "-j DNAT --to-destination 10.100.0.10\n"
    )
    calls = []
    with (
        mock.patch.object(hostns, "fip_rules", return_value=saved),
        mock.patch.object(hostns, "fip_link", return_value="eth0"),
        mock.patch.object(sh, "run", side_effect=lambda c: calls.append(c) or ""),
    ):
        hostns.ensure_fip_nat(
            "10.100.0.10", [{"public": "203.0.113.7"}], "evpn-fip-p1", 10000
        )
    joined = [" ".join(str(x) for x in c) for c in calls]
    assert any("neigh replace proxy 203.0.113.7 dev eth0" in j for j in joined)


def test_a_record_the_responder_cannot_encode_does_not_kill_it():
    """One responder serves every guest of the hypervisor, so a lease no
    DHCP option can carry (or a filename longer than the BOOTP field) must
    cost that one reply, not everyone else's DHCP and DNS."""
    assert evpn_nf._lease_seconds({"lease_seconds": 2**40}) == 0xFFFFFFFF
    assert evpn_nf._lease_seconds({"lease_seconds": -5}) == 60
    assert evpn_nf._lease_seconds({"lease_seconds": "nonsense"}) == 86400
    reply = evpn_nf.build_reply(
        b"abcd",
        0,
        "52:54:00:aa:bb:cc",
        5,
        {"ipv4": "10.0.0.5", "lease_seconds": 2**40, "filename": "ы" * 200},
        "10.0.0.0/24",
        "10.0.0.1",
    )
    assert reply


@pytest.mark.parametrize("rules", [[], [{"direction": "egress", "proto": "icmp"}]])
@pytest.mark.parametrize("identity", [0, 5])
@pytest.mark.parametrize("port_security", [False, True])
@pytest.mark.parametrize("sources", [["10.42.0.7"], [], ["bogus"]])
@pytest.mark.parametrize("mac", ["52:54:00:aa:bb:cc", "not-a-mac"])
def test_the_sg_check_asks_exactly_what_the_apply_installs(
    rules, identity, port_security, sources, mac
):
    with (
        mock.patch.object(sh, "run_flow_bundle") as bundle,
        mock.patch.object(evpn_flows, "cut_revoked_sessions"),
    ):
        evpn_flows.ensure_security_group(
            "7",
            3,
            rules,
            "0x1",
            mac,
            delivery_ofport="9",
            identity=identity,
            sources=sources,
            port_security=port_security,
        )
    lines = bundle.call_args[0][0] if bundle.called else []
    installs = any(line.startswith("flow add") for line in lines)
    assert installs == evpn_flows.security_group_installs(
        rules, mac, identity=identity, sources=sources, port_security=port_security
    )


def test_only_both_legs_count_as_routable():
    """Half the pair is a namespace that can be answered but not reached, or
    the reverse — either one is as broken as neither."""
    both = (
        "-A FORWARD -i upl9105 -m comment --comment %s -j ACCEPT\n"
        "-A FORWARD -o upl9105 -m comment --comment %s -j ACCEPT\n"
        % (hostns.TRANSFER_FORWARD_TAG, hostns.TRANSFER_FORWARD_TAG)
    )
    one = "-A FORWARD -i upl9106 -m comment --comment %s -j ACCEPT\n" % (
        hostns.TRANSFER_FORWARD_TAG
    )
    # Somebody else's accept on the same interface is not ours to count.
    untagged = "-A FORWARD -o upl9107 -j ACCEPT\n"
    with mock.patch.object(sh, "run", return_value=both + one + untagged):
        assert hostns.forwarded_vnis() == {9105}

    with mock.patch.object(sh, "run", side_effect=FileNotFoundError):
        assert hostns.forwarded_vnis() is None


def test_the_snapshot_keeps_only_permanent_neighbours(dirs):
    """A guest's entry is programmed, never learned: an INCOMPLETE or
    FAILED row is the kernel trying to ARP for something it cannot reach —
    the very state this check exists to catch, not evidence against it."""
    listing = json.dumps(
        [
            {"dst": "10.42.0.7", "lladdr": "52:54:00:AA:BB:CC", "state": ["PERMANENT"]},
            {"dst": "10.42.0.8", "state": ["INCOMPLETE"]},
            {"dst": "10.42.0.9", "lladdr": "52:54:00:aa:bb:dd", "state": ["STALE"]},
        ]
    )
    with mock.patch.object(sh, "run", return_value=listing):
        found = state.snapshot_neighbours({"vni10001", "notavni", "vni"})
    assert found == {10001: {"10.42.0.7": "52:54:00:aa:bb:cc"}}

    with mock.patch.object(
        sh, "run", side_effect=subprocess.CalledProcessError(1, "ip")
    ):
        assert state.snapshot_neighbours({"vni10001"}) == {10001: None}
    assert state.snapshot_neighbours(None) is None


def test_the_snapshot_marks_an_unreadable_ovs_unknown(dirs):
    """`_snapshot_ovs` must not turn a failed read into an empty host."""
    with mock.patch.object(state, "ovs_rows", return_value=None):
        assert state.snapshot_ovs() == {
            "ports": None,
            "evpn_ports": None,
            "tags": None,
        }


def test_an_egress_that_lost_its_leg_is_rebuilt(dirs):
    """The repair behind the check: with the leg gone the namespace serves
    nothing, and it cannot be half-rebuilt — the veths still inside it
    would collide with the new ones — so it is torn down and built again."""
    dhcp = {
        "cidr": "10.42.0.0/24",
        "routers": [{"to": "0.0.0.0/0", "via": "10.42.0.1"}],
        "mtu": 1450,
    }
    ns = hostns.vni_ns(9001)
    calls = []

    live = {ns}

    def run(cmd):
        calls.append(cmd)
        if cmd[:3] in (
            [base.IP_BIN, "-json", "route"],
            [base.IP_BIN, "-json", "addr"],
        ):
            return "[]"
        if cmd[:3] == [base.IP_BIN, "netns", "del"]:
            live.discard(cmd[-1])
        if cmd[:3] == [base.IP_BIN, "netns", "list"]:
            return "".join("%s (id: 0)\n" % n for n in live)
        if "ofport" in cmd:
            # The leg is gone from the EVPN bridge until it is plugged again.
            plugged = any(
                "add-port" in c and hostns.egress_leg(9001) in c for c in calls
            )
            return "30001\n" if plugged else ""
        if "mtu" in cmd:
            return "1450\n"
        return ""

    sh.write_atomic(
        hostns.egress_conf_path(9001),
        json.dumps({"routes": ["10.42.0.1/32"], "vni": 9001}),
    )
    with mock.patch.object(sh, "run", side_effect=run):
        hostns.ensure_vni_egress(9001, dhcp, ["65001:9001"])

    # The namespace stays — it belongs to the VNI, not to its egress — but
    # the legs are torn down and built again inside it.
    assert not any(c[:3] == [base.IP_BIN, "netns", "del"] and ns in c for c in calls)
    assert any(
        c[:5] == [base.IP_BIN, "netns", "exec", ns, base.IP_BIN] and "del" in c
        for c in calls
    )
    assert any(c[:4] == [base.IP_BIN, "link", "add", "gw9001"] for c in calls)


EGRESS_DHCP = {
    "cidr": "10.42.0.0/24",
    "routers": [{"to": "0.0.0.0/0", "via": "10.42.0.1"}],
    "mtu": 1450,
}


def _guard_run(calls, connected=("10.20.0.0/24",), saved=""):
    """A `_run` mock that answers the two questions the egress guard asks.

    ``connected`` is what the host reports as its own networks and ``saved``
    what iptables-save already finds in the namespace. Every `-C` check
    fails, so each wanted rule is one visible insert.
    """
    plain = _two_bridge_run(calls=calls)

    def run(cmd):
        if "route" in cmd and "scope" in cmd:
            calls.append(cmd)
            return json.dumps([{"dst": dst, "dev": "eth0"} for dst in connected])
        if base.IPTABLES_SAVE_BIN in cmd:
            calls.append(cmd)
            return saved
        if base.IPTABLES_BIN in cmd and "-C" in cmd:
            calls.append(cmd)
            raise subprocess.CalledProcessError(1, cmd)
        return plain(cmd)

    return run


def _inserted(calls):
    """The guard rules this run put into the namespace's FORWARD chain."""
    return [
        c
        for c in calls
        if base.IPTABLES_BIN in c and "-I" in c and hostns.FABRIC_GUARD_TAG in c
    ]


def test_the_egress_keeps_a_guest_out_of_everything_internal(dirs):
    """The overlay's isolation is worth nothing while the guest can address
    the transport that carries it — and "the transport" is not only what
    this host is plugged into. An internal network behind a router is in no
    routing table here, so a guard built from what the host can see would
    have covered it by service port and by nothing else."""
    calls = []
    with mock.patch.object(
        sh,
        "run",
        side_effect=_guard_run(calls, connected=("10.20.0.0/24", "203.0.113.0/24")),
    ):
        hostns.ensure_vni_egress(9100, EGRESS_DHCP, ["65001:9100"])

    rules = [" ".join(c) for c in _inserted(calls)]
    ns = hostns.vni_ns(9100)
    assert all(ns in rule for rule in rules)
    # The whole of the space that is not globally routable, whatever
    # protocol a guest tries and whether or not this host is on it.
    for prefix in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10"):
        assert any("-d %s" % prefix in rule and "DROP" in rule for rule in rules)
    # A network inside that space is not repeated as a rule of its own: the
    # set must not grow with every interface the host gains.
    assert not any("-d 10.20.0.0/24" in rule for rule in rules)
    # A publicly-addressed one this host *is* on still needs its own rule —
    # there the space above covers nothing.
    assert any("-d 203.0.113.0/24" in rule and "DROP" in rule for rule in rules)
    # ... including the fabric's own plumbing: a transfer address belongs to
    # the root namespace, so reaching one is reaching the host itself, one
    # hop short of everything else this guard covers.
    assert any("-d %s" % hostns.transfer_net() in rule for rule in rules)
    # ... and the fabric's own protocols, wherever they are addressed: a
    # second site's VTEPs are not in this host's routing table, and a guest
    # that reaches port 4789 injects a frame into whatever VNI it names.
    assert any("-p udp --dport 4789" in rule for rule in rules)
    assert any("-p tcp --dport 179" in rule for rule in rules)
    assert any("-p tcp --dport 50051" in rule for rule in rules)


def test_the_guard_covers_an_address_the_host_holds_off_any_link(dirs):
    """A /32 on `lo` (a router id, a service address) has no on-link route,
    so the guard built from routes left it -- the host itself, every service
    it binds to 0.0.0.0 -- one hop from a guest's gateway."""
    calls = []
    guard = _guard_run(calls, connected=("203.0.113.0/24",))
    held = _addr_show(["198.51.100.7", "203.0.113.5", "10.20.0.3"])

    def run(cmd):
        if cmd[:4] == [base.IP_BIN, "-json", "addr", "show"]:
            return held
        return guard(cmd)

    with mock.patch.object(sh, "run", side_effect=run):
        hostns.ensure_vni_egress(9100, EGRESS_DHCP, ["65001:9100"])

    rules = [" ".join(c) for c in _inserted(calls)]
    assert any("-d 198.51.100.7/32" in rule and "DROP" in rule for rule in rules)
    # already covered by the space and the on-link network: no rule of its own
    assert not any("-d 203.0.113.5/32" in rule for rule in rules)
    assert not any("-d 10.20.0.3/32" in rule for rule in rules)


def test_the_guard_is_repaired_on_an_egress_that_is_already_built(dirs):
    """A firewall flushed inside the namespace leaves the egress config, the
    leg and the routes exactly as they were — and the guest free. So the
    guard is asserted before the "nothing changed" shortcut, not after it."""
    sh.write_atomic(
        hostns.egress_conf_path(9101),
        json.dumps({"routes": ["10.42.0.1/32"], "vni": 9101}),
    )
    calls = []

    def run(cmd):
        if "ofport" in cmd:
            return "30001\n"  # the leg is plugged: nothing to rebuild
        if cmd[-1].endswith("/mtu"):
            return "1450\n"  # ... and built with the MTU the subnet asks for
        return _guard_run(calls)(cmd)

    with mock.patch.object(sh, "run", side_effect=run):
        hostns.ensure_vni_egress(9101, EGRESS_DHCP, ["65001:9101"])

    assert not any(c[:4] == [base.IP_BIN, "link", "add", "gw9101"] for c in calls)
    assert _inserted(calls)


def test_a_network_the_host_left_stops_being_blocked_and_only_then(dirs):
    """The set follows the host's interfaces, so it has to be reconciled —
    but a guard is removed only after the one that replaces it is in, or the
    reconcile itself is the window."""
    stale = (
        "-A FORWARD -i gw9102 -d 10.99.0.0/24 -m comment --comment %s -j DROP"
        % hostns.FABRIC_GUARD_TAG
    )
    keep = (
        "-A FORWARD -i gw9102 -p udp -m udp --dport 4789 "
        "-m comment --comment %s -j DROP" % hostns.FABRIC_GUARD_TAG
    )
    # The same drop as `keep`, from before the guard was scoped to the leg
    # the guests are on: it blocked the way *in* to a floating address as
    # well, so it is a rule to be replaced and not one to be left alone.
    unscoped = (
        "-A FORWARD -p udp -m udp --dport 4789 -m comment --comment %s -j DROP"
        % hostns.FABRIC_GUARD_TAG
    )
    foreign = "-A FORWARD -d 10.99.0.0/24 -j DROP"  # somebody else's rule
    calls = []
    with mock.patch.object(
        sh,
        "run",
        side_effect=_guard_run(
            calls,
            connected=("10.20.0.0/24",),
            saved="\n".join([stale, keep, unscoped, foreign]),
        ),
    ):
        hostns.ensure_vni_egress(9102, EGRESS_DHCP, ["65001:9102"])

    order = [" ".join(c) for c in calls]
    deletes = [rule for rule in order if base.IPTABLES_BIN in rule and " -D " in rule]
    assert any("10.99.0.0/24" in rule for rule in deletes)
    # the rule that is still wanted stays, and an untagged rule is not ours
    assert not any("4789" in rule and "-i gw9102" in rule for rule in deletes), (
        "the scoped drop that is still wanted is left alone"
    )
    assert any("4789" in rule and "-i gw9102" not in rule for rule in deletes), (
        "its unscoped predecessor is replaced, not kept beside it"
    )
    assert not any(rule.endswith("-d 10.99.0.0/24 -j DROP") for rule in deletes)
    inserted_at = min(i for i, rule in enumerate(order) if " -I " in rule)
    assert inserted_at < min(i for i, rule in enumerate(order) if " -D " in rule)


@pytest.mark.parametrize("query", ["route", "addr"])
@pytest.mark.parametrize(
    "failure",
    ["command", "missing", "json", "shape", "row", "partial", "record", "nested", "ip"],
)
def test_the_guard_survives_a_host_that_cannot_be_asked(dirs, query, failure):
    """A command that failed is not an answer: an unreadable routing table
    must not be read as "this host is on no networks", which would take the
    guard down at exactly the moment nothing else is working either."""
    stale = (
        "-A FORWARD -i gw9103 -d 203.0.113.0/24 -m comment --comment %s -j DROP\n"
        "-A FORWARD -i gw9103 -d 198.51.100.7/32 -m comment --comment %s -j DROP"
    ) % (hostns.FABRIC_GUARD_TAG, hostns.FABRIC_GUARD_TAG)
    sh.write_atomic(
        hostns.egress_conf_path(9103),
        json.dumps({"routes": ["10.42.0.1/32"], "vni": 9103}),
    )
    calls = []
    guard = _guard_run(calls, saved=stale)

    def run(cmd):
        if cmd[:4] == [base.IP_BIN, "-json", query, "show"]:
            calls.append(cmd)
            if failure == "command":
                raise subprocess.CalledProcessError(1, cmd)
            if failure == "missing":
                raise FileNotFoundError(base.IP_BIN)
            if failure == "json":
                return "not json"
            if failure == "shape":
                return "{}"
            if failure == "row":
                return "[null]"
            if failure == "partial":
                valid = (
                    {"dst": "203.0.113.0/24"}
                    if query == "route"
                    else {
                        "ifname": "lo",
                        "addr_info": [{"family": "inet", "local": "198.51.100.7"}],
                    }
                )
                return json.dumps([valid, None])
            if failure == "record":
                return "[{}]"
            if failure == "nested":
                return json.dumps(
                    [{"dst": "not a prefix"}]
                    if query == "route"
                    else [{"ifname": "lo", "addr_info": {}}]
                )
            return json.dumps(
                [{"dst": None}]
                if query == "route"
                else [
                    {
                        "ifname": "lo",
                        "addr_info": [{"family": "inet", "local": "invalid"}],
                    }
                ]
            )
        return guard(cmd)

    with mock.patch.object(sh, "run", side_effect=run):
        with pytest.raises(
            (subprocess.CalledProcessError, FileNotFoundError, ValueError, RuntimeError)
        ):
            hostns.ensure_vni_egress(9103, EGRESS_DHCP, ["65001:9103"])

    assert not any(base.IPTABLES_BIN in c for c in calls)
    assert not any("del" in c or "add-port" in c for c in calls)
    assert 9103 not in hostns._GUARDED_VNIS

    # A successful retry may collect a route the host has really left.
    calls.clear()
    with mock.patch.object(sh, "run", side_effect=guard):
        hostns.ensure_vni_egress(9103, EGRESS_DHCP, ["65001:9103"])
    assert any(
        base.IPTABLES_BIN in c and "-D" in c and "203.0.113.0/24" in c for c in calls
    )


def test_a_new_egress_waits_for_the_host_network_snapshot(dirs):
    calls = []
    guard = _guard_run(calls)

    def run(cmd):
        if "route" in cmd and "scope" in cmd:
            raise subprocess.CalledProcessError(1, cmd)
        return guard(cmd)

    with mock.patch.object(sh, "run", side_effect=run):
        with pytest.raises(subprocess.CalledProcessError):
            hostns.ensure_vni_egress(9103, EGRESS_DHCP, ["65001:9103"])

    assert not any(base.IPTABLES_BIN in c for c in calls)
    assert not any("del" in c or "add-port" in c for c in calls)
    assert not os.path.exists(hostns.egress_conf_path(9103))


def test_an_egress_left_half_built_is_cleared_before_the_next_build(dirs):
    """The config is written last: a build that failed after `link add`
    leaves veth ends and no config, and building on top of them fails on
    EEXIST for as long as they are there."""
    calls = []
    with mock.patch.object(sh, "run", side_effect=_guard_run(calls)):
        hostns.ensure_vni_egress(9105, EGRESS_DHCP, ["65001:9105"])
    joined = [" ".join(str(x) for x in c) for c in calls]
    first_add = next(i for i, j in enumerate(joined) if "link add gw9105" in j)
    assert any("link del gw9105-br" in j for j in joined[:first_add])


def test_the_guard_is_asserted_once_per_vni_in_an_iteration(dirs):
    """It belongs to the VNI, and a hypervisor with fifty guests on one
    network must not pay for it fifty times."""
    calls = []
    with mock.patch.object(sh, "run", side_effect=_guard_run(calls)):
        hostns.ensure_vni_egress(9104, EGRESS_DHCP, ["65001:9104"])
        first = len(_inserted(calls))
        hostns.ensure_vni_egress(9104, EGRESS_DHCP, ["65001:9104"])
    assert first and len(_inserted(calls)) == first


def test_the_vni_port_is_created_once_and_moved_into_its_namespace(dirs):
    """The port is br-int's (so flows can output to it) and the namespace's
    (so its address and neighbours belong to the tenant). A port that OVS
    recreated in the root namespace is moved back."""
    calls = []
    with mock.patch.object(sh, "run", side_effect=_two_bridge_run(calls=calls)):
        ofport = hostns.ensure_vni_nf_port(7)
    assert ofport == 1001  # what the mocked OVS reports
    assert any(
        c[:4] == [base.OVSVSCTL_BIN, "--may-exist", "add-port", base.BR_INT]
        and hostns.nf_port(7) in c
        for c in calls
    )
    assert any(
        c[:3] == [base.IP_BIN, "link", "set"] and "netns" in c and hostns.vni_ns(7) in c
        for c in calls
    )
    # the metadata address is on it, inside the namespace
    assert any(
        c[:4] == [base.IP_BIN, "netns", "exec", hostns.vni_ns(7)]
        and "%s/32" % base.METADATA_IP in c
        for c in calls
    )


def test_the_vni_port_routes_nothing_it_is_handed(dirs):
    """Intercepts claim ports whatever the address, so a guest could punt
    `core:11011` or a host's 179 into the namespace, which routed it on
    past the fabric guard (it watches the gateway leg only). The port may
    reach the namespace's own sockets and nothing through it, from before
    the port exists."""
    calls = []
    inner = _two_bridge_run(calls=calls)

    def run(cmd):
        if "-C" in cmd:
            calls.append(cmd)
            raise subprocess.CalledProcessError(1, cmd)  # nothing installed yet
        return inner(cmd)

    with mock.patch.object(sh, "run", side_effect=run):
        hostns.ensure_vni_nf_port(7)
    drop = next(
        i
        for i, c in enumerate(calls)
        if c[:4] == [base.IP_BIN, "netns", "exec", hostns.vni_ns(7)]
        and ("-I" in c or "-A" in c)
    )
    rule = calls[drop]
    assert rule[rule.index("-t") + 1 :][:3] in (
        ["mangle", "-I", "FORWARD"],
        ["mangle", "-A", "FORWARD"],
    )
    assert rule[-2:] == ["-j", "DROP"]
    assert rule[rule.index("-i") + 1] == hostns.nf_port(7)
    plugged = next(
        i
        for i, c in enumerate(calls)
        if c[:3] == [base.OVSVSCTL_BIN, "--may-exist", "add-port"]
    )
    assert drop < plugged


def test_egress_export_rt_is_derived_from_the_underlay_address():
    """Two hosts must never share the leg RT (a collision re-creates the
    hairpin the unique RT exists to prevent)."""

    def run_for(ip):
        def run(cmd):
            if cmd[0] == base.IP_BIN and "route" in cmd:
                return json.dumps([{"prefsrc": ip}])
            return ""

        return run

    with mock.patch.object(sh, "run", side_effect=run_for("10.77.0.11")):
        first = hostns.egress_exp_rt("65001", 10000)
    with mock.patch.object(sh, "run", side_effect=run_for("10.77.0.12")):
        second = hostns.egress_exp_rt("65001", 10000)
    assert first != second
    assert int(first.split(":")[1]) < 2**32


def test_the_boot_script_a_guest_is_sent_for_exists():
    """The control plane has pointed guests at `/boot/boot.ipxe` since the
    function existed, and it was served out of a directory on disk that only
    ever got created empty — so netboot over an overlay answered 404 and said
    nothing about why. The script is a constant: iPXE fills in `${uuid}` from
    the machine's own SMBIOS, which is the uuid the boot API answers for. So
    the daemon composes it, and there is no file to be missing."""
    assert evpn_proxy.BOOT_SCRIPT.startswith("#!ipxe")
    assert "chain http://169.254.169.254/v1/boots/${uuid}" in evpn_proxy.BOOT_SCRIPT


def test_the_last_guest_takes_the_responder_with_it(dirs):
    """A VNI's directory holds guests *and* what its functions answer with,
    and the two are collected on different schedules. Counting a function's
    settings as a guest meant the last guest of a host never looked like the
    last one, so the daemon serving nobody was never stopped."""
    records = dirs / "nf"
    (records / "10001").mkdir(parents=True)
    (records / "10001" / "nf-dhcp.json").write_text("{}")
    (records / "10001" / "nf-dns.json").write_text("{}")
    assert not nf.has_served_guests()

    (records / "10001" / "abc.json").write_text("{}")
    assert nf.has_served_guests()


def _addr_show(addresses):
    return json.dumps(
        [
            {
                "ifname": "eth0",
                "addr_info": [{"family": "inet", "local": a} for a in addresses],
            }
        ]
    )


def test_the_guard_is_a_set_of_destinations_not_of_services(dirs):
    """The requirement, stated once: what leaves the fabric may not be
    addressed to anything internal — not "not on these ports".

    A service list is wrong the day somebody moves a service, and an
    internal network behind a router is invisible from this host. So the
    check is that every private destination is refused whether or not the
    host has ever heard of it, and that a public one is not.
    """
    import re

    calls = []
    with mock.patch.object(sh, "run", side_effect=_guard_run(calls, connected=())):
        hostns.ensure_vni_egress(9105, EGRESS_DHCP, ["65001:9105"])
    blocked = [
        ipaddress.ip_network(re.search(r"-d (\S+)", " ".join(c)).group(1))
        for c in _inserted(calls)
        if "-d " in " ".join(c)
    ]

    def refused(address):
        addr = ipaddress.ip_address(address)
        return any(addr in net for net in blocked)

    # the platform's own world, in every shape it takes
    for address in (
        "10.20.0.2",  # a core on a flat underlay
        "192.168.100.2",  # a nested core behind a border
        "172.20.5.1",  # somebody's management vlan
        "100.100.0.1",  # a provider's CGNAT range
        "169.254.169.254",  # the metadata address of another host
        "10.199.0.1",  # the fabric's own transfer plumbing
    ):
        assert refused(address), address
    # ... and the internet, which is what the leak is for
    for address in ("8.8.8.8", "1.1.1.1", "93.184.216.34"):
        assert not refused(address), address


GATEWAY_CASES = (
    # the plain case, and the one that was broken: the default written second
    ([{"to": "0.0.0.0/0", "via": "10.100.0.1"}], "10.100.0.1"),
    (
        [
            {"to": "10.0.0.0/8", "via": "10.100.0.9"},
            {"to": "0.0.0.0/0", "via": "10.100.0.1"},
        ],
        "10.100.0.1",
    ),
    # spelled as `default`, as a route may be
    ([{"to": "default", "via": "10.100.0.2"}], "10.100.0.2"),
    # no default route: no gateway, and so no egress — the same answer the
    # guest gets, rather than a namespace holding an address nobody was told
    ([{"to": "10.0.0.0/8", "via": "10.100.0.9"}], None),
    ([], None),
    (None, None),
    # junk in the list is skipped, not crashed on
    (["not-a-route", {"to": "0.0.0.0/0", "via": "10.100.0.1"}], "10.100.0.1"),
)


@pytest.mark.parametrize("routers,expected", GATEWAY_CASES)
def test_the_gateway_is_the_default_route_not_the_first_one(routers, expected):
    """The host builds its egress on the address the guest was handed.

    Taking the first route with a `via` instead meant a subnet whose default
    was written second told the guest 10.100.0.1 and held 10.100.0.9 — the
    guest's traffic left for an address no namespace had.
    """
    assert evpn_records.default_gateway(routers) == expected


def test_the_namespace_is_made_routable_in_the_root_chain(dirs):
    """A hypervisor that runs libvirt refuses to forward into its networks
    by default — libvirt puts a blanket REJECT at the top of its own chains
    and re-adds it whenever a network is created. So the platform's own path
    out of the namespace (the proxy fetching what a guest was told to fetch)
    and the way in to a floating address are asserted at the head of the
    root's FORWARD chain, above the jumps into libvirt's."""
    calls = []
    with mock.patch.object(sh, "run", side_effect=_guard_run(calls)):
        hostns.ensure_vni_egress(9103, EGRESS_DHCP, ["65001:9103"])

    root = [
        " ".join(c)
        for c in calls
        if base.IPTABLES_BIN in c
        and "netns" not in c
        and hostns.TRANSFER_FORWARD_TAG in " ".join(c)
        and " -I " in " ".join(c)
    ]
    assert any("-i upl9103" in rule for rule in root), "what leaves the namespace"
    assert any("-o upl9103" in rule for rule in root), "and what is delivered into it"
    for rule in root:
        assert "-I FORWARD" in rule, "at the head, above libvirt's own chains"


@pytest.mark.parametrize("port_security", [False, True])
def test_nf_identity_is_pinned_even_without_general_anti_spoof(port_security):
    with mock.patch.object(sh, "run_flow_bundle") as bundle:
        evpn_flows.ensure_port_nf_intercepts(
            {"dhcp": {}, "dns": {}, "proxy": {"ports": [11020]}},
            7,
            42,
            "52:54:00:aa:bb:cc",
            "0x1",
            sources=["10.42.0.7"],
            port_security=port_security,
        )
    intercepts = [line for line in bundle.call_args.args[0] if "tp_dst=" in line]
    assert intercepts
    for line in intercepts:
        if "tp_dst=67," in line:
            assert "nw_src=" not in line
        else:
            assert "nw_src=10.42.0.7," in line
            assert "dl_src=52:54:00:aa:bb:cc," in line


def test_nf_without_an_address_only_allows_dhcp():
    with mock.patch.object(sh, "run_flow_bundle") as bundle:
        evpn_flows.ensure_port_nf_intercepts(
            {"dhcp": {}, "dns": {}, "proxy": {}},
            7,
            42,
            "52:54:00:aa:bb:cc",
            "0x1",
            sources=[],
        )
    intercepts = [line for line in bundle.call_args.args[0] if "tp_dst=" in line]
    assert len(intercepts) == 1
    assert "tp_dst=67," in intercepts[0]


def test_failed_sg_revocation_is_retried(tmp_path):
    path = tmp_path / "rules.json"
    previous = [{"direction": "egress", "proto": "tcp", "port": 443}]
    wanted = [{"direction": "egress", "proto": "none"}]
    with mock.patch.object(base, "SG_RULES_PATH", str(path)):
        evpn_flows.cut_revoked_sessions("port", 42, previous, "10.42.0.7")
        with mock.patch.object(sh, "appctl") as flush:
            flush.side_effect = subprocess.CalledProcessError(1, "ovs-appctl")
            with pytest.raises(subprocess.CalledProcessError):
                evpn_flows.cut_revoked_sessions("port", 42, wanted, "10.42.0.7")
            assert json.loads(path.read_text())["port"] == evpn_flows._canonical_rules(
                previous
            )
            flush.side_effect = None
            evpn_flows.cut_revoked_sessions("port", 42, wanted, "10.42.0.7")
            assert flush.call_count == 2
            assert json.loads(path.read_text())["port"] == evpn_flows._canonical_rules(
                wanted
            )
            evpn_flows.cut_revoked_sessions("port", 42, wanted, "10.42.0.7")
            assert flush.call_count == 2


@pytest.mark.parametrize("suffix", [",actions=output:42", " actions=output:42"])
def test_snapshot_distinguishes_dhcp_from_unguarded_platform_flows(suffix):
    dumped = (
        "cookie=0x1,priority=100,udp,in_port=7,tp_dst=67" + suffix + "\n"
        "cookie=0x2,priority=110,tcp,in_port=8,tp_dst=80" + suffix + "\n"
        "cookie=0x3,priority=110,tcp,dl_src=52:54:00:aa:bb:cc,"
        "nw_src=10.42.0.7,in_port=9,tp_dst=80" + suffix
    )
    with (
        mock.patch.object(sh, "ofctl", return_value=dumped),
        mock.patch.object(state, "snapshot_ovs", return_value={}),
        mock.patch.object(state, "snapshot_plugged_ifaces", return_value=None),
        mock.patch.object(hostns, "netns_names", return_value=set()),
        mock.patch.object(hostns, "forwarded_vnis", return_value=None),
        mock.patch.object(state, "service_states", return_value={}),
    ):
        snapshot = state.snapshot_dataplane()
    assert snapshot["unprotected_nf"] == {"0x2"}
    assert snapshot["cookies"] == {1, 2, 3}


@pytest.mark.parametrize("input_guard", [False, True])
def test_nf_guard_closes_the_gateway_path_to_listeners(input_guard):
    saved = "-A FORWARD -i nf10000 -m comment --comment evpn-nf-guard -j DROP\n"
    if input_guard:
        saved += (
            "-A INPUT -i gw10000 -p tcp -m comment --comment evpn-nf-guard -j DROP\n"
        )
    with mock.patch.object(hostns, "_iptables_save", return_value=saved):
        assert hostns.nf_guarded("vni10000") is input_guard


def test_nf_apply_blocks_gateway_tcp_input_without_blocking_egress():
    with mock.patch.object(hostns, "ensure_rule") as rules:
        hostns.ensure_nf_guard(10000)
    assert (
        mock.call(
            "INPUT",
            "-i",
            "gw10000",
            "-p",
            "tcp",
            "-m",
            "comment",
            "--comment",
            hostns.NF_GUARD_TAG,
            "-j",
            "DROP",
            ns="vni10000",
            table="mangle",
        )
        in rules.call_args_list
    )


def test_nf_unit_uses_the_agents_existing_host_key(tmp_path):
    key = tmp_path / "private_key"
    key.write_text("secret")
    host = sys_uuid.uuid4()
    with (
        mock.patch.object(
            nf.cfg,
            "CONF",
            mock.Mock(universal_agent=mock.Mock(private_key_path=str(key))),
        ),
        mock.patch.object(nf.ua_utils, "node_uuid", return_value=host),
    ):
        unit = nf.render_nf_unit()
    assert "EXORDOS_BOOT_PROXY_KEY_FILE=%s" % key in unit
    assert "EXORDOS_BOOT_PROXY_HOST=%s" % host in unit
    assert "secret" not in unit


def test_existing_nf_unit_without_delegation_is_reconciled(tmp_path):
    unit = tmp_path / "nf.service"
    unit.write_text("old responder unit")
    with (
        mock.patch.object(base, "NF_UNIT_PATH", str(unit)),
        mock.patch.object(nf, "render_nf_unit", return_value="signed responder unit"),
        mock.patch.object(state, "service_is_down", return_value=False),
    ):
        assert nf.missing_nf_responder() == ["nf responder credentials"]
        unit.write_text("signed responder unit")
        assert nf.missing_nf_responder() == []


def test_existing_nf_records_preserve_gateways_during_upgrade(dirs):
    path = dirs / "nf" / "10001" / "old-port.json"
    sh.write_atomic(str(path), json.dumps(EGRESS_DHCP))
    new = {
        **EGRESS_DHCP,
        "cidr": "10.43.0.0/24",
        "routers": [{"to": "default", "via": "10.43.0.1"}],
    }
    assert hostns._egress_demand(10001).render(new)[0] == {
        "10.42.0.1": "10.42.0.1/24",
        "10.43.0.1": "10.43.0.1/24",
    }
    sh.write_atomic(hostns.egress_port_path(10001, "old-port"), "{}")
    assert hostns._egress_demand(10001).render(new)[0] == {"10.43.0.1": "10.43.0.1/24"}


def test_egress_cycle_tracks_gateway_and_mtu_changes_and_deletion(dirs, monkeypatch):
    monkeypatch.setattr(hostns, "_EGRESS_DEMANDS", {})
    second = {
        **EGRESS_DHCP,
        "cidr": "10.43.0.0/24",
        "routers": [{"to": "default", "via": "10.43.0.1"}],
        "mtu": 1400,
    }
    calls = []
    normal_run = _two_bridge_run(calls=calls)

    def run(cmd):
        if "-json" in cmd and "addr" in cmd:
            calls.append(cmd)
            return json.dumps(
                [
                    {
                        "addr_info": [
                            {"family": "inet", "local": "10.42.0.1", "prefixlen": 24},
                            {"family": "inet", "local": "10.43.0.1", "prefixlen": 24},
                        ]
                    }
                ]
            )
        return normal_run(cmd)

    with mock.patch.object(sh, "run", side_effect=run):
        hostns.ensure_vni_egress(10001, EGRESS_DHCP, ["65001:10001"], "first")
        hostns.ensure_vni_egress(10001, EGRESS_DHCP, ["65001:10001"], "second")
        hostns.ensure_vni_egress(10001, second, ["65001:10001"], "second")
        assert hostns._egress_demand(10001).render({}) == (
            {"10.42.0.1": "10.42.0.1/24", "10.43.0.1": "10.43.0.1/24"},
            "1400",
        )
        hostns.ensure_vni_egress(
            10001, {**EGRESS_DHCP, "mtu": 1300}, ["65001:10001"], "first"
        )
        assert hostns._egress_demand(10001).render({})[1] == "1300"
        hostns.forget_egress_port(10001, "first")
        assert hostns._egress_demand(10001).render({}) == (
            {"10.43.0.1": "10.43.0.1/24"},
            "1400",
        )
        conf = json.loads(pathlib.Path(hostns.egress_conf_path(10001)).read_text())
        assert conf["routes"] == ["10.43.0.1/32", "0.0.0.0/0"]
        assert any("del" in call and "10.42.0.1/24" in call for call in calls)
        hostns.forget_egress_port(10001, "second")
        assert os.path.exists(hostns.egress_conf_path(10001))
        assert hostns._egress_demand(10001).render({}) == ({}, "1450")
        hostns.gc_vni(10001)
        assert 10001 not in hostns._EGRESS_DEMANDS
        hostns.ensure_vni_egress(10001, EGRESS_DHCP, ["65001:10001"], "first")
        assert hostns._egress_demand(10001).render({}) == (
            {"10.42.0.1": "10.42.0.1/24"},
            "1450",
        )


def test_failed_egress_change_does_not_skip_restoring_previous_demand(
    dirs, monkeypatch
):
    monkeypatch.setattr(hostns, "_EGRESS_DEMANDS", {})
    with mock.patch.object(sh, "run", side_effect=_two_bridge_run()):
        hostns.ensure_vni_egress(10001, EGRESS_DHCP, ["65001:10001"], "port")
        with mock.patch.object(hostns, "_sync_egress_gateways") as sync:
            sync.side_effect = subprocess.CalledProcessError(1, "ip addr")
            with pytest.raises(subprocess.CalledProcessError):
                hostns.ensure_vni_egress(
                    10001, {**EGRESS_DHCP, "mtu": 1300}, ["65001:10001"], "port"
                )
            sync.side_effect = None
            hostns.ensure_vni_egress(10001, EGRESS_DHCP, ["65001:10001"], "port")
            assert sync.call_count == 2


def test_egress_prefix_choice_keeps_file_order_during_cidr_change(dirs, monkeypatch):
    monkeypatch.setattr(hostns, "_EGRESS_DEMANDS", {})
    changed = {**EGRESS_DHCP, "cidr": "10.42.0.0/16"}
    for port in ("a", "b"):
        sh.write_atomic(hostns.egress_port_path(10001, port), json.dumps(EGRESS_DHCP))
    assert hostns._egress_demand(10001).render({})[0] == {"10.42.0.1": "10.42.0.1/24"}
    with mock.patch.object(sh, "run", side_effect=_two_bridge_run()):
        hostns.ensure_vni_egress(10001, changed, ["65001:10001"], "a")
        assert hostns._egress_demand(10001).render({})[0] == {
            "10.42.0.1": "10.42.0.1/24"
        }
        hostns.forget_egress_port(10001, "b")
        assert hostns._egress_demand(10001).render({})[0] == {
            "10.42.0.1": "10.42.0.1/16"
        }


def test_unreadable_gateway_declaration_does_not_destroy_egress(dirs):
    sh.write_atomic(hostns.egress_port_path(10001, "peer"), "broken")
    with mock.patch.object(hostns, "gc_vni_egress") as collect:
        with pytest.raises(json.JSONDecodeError):
            hostns.ensure_vni_egress(10001, EGRESS_DHCP, ["65001:10001"])
        collect.assert_not_called()


def test_no_gateway_demand_does_not_collect_shared_fips(dirs):
    path = hostns.egress_conf_path(10001)
    sh.write_atomic(path, json.dumps({"imp_rt": ["65001:10001"]}))
    with mock.patch.object(hostns, "gc_vni_egress") as collect:
        hostns.ensure_vni_egress(10001, {}, ["65001:10001"])
        collect.assert_not_called()
    assert os.path.exists(path)


def test_missing_namespace_gateway_is_rebuilt(dirs):
    path = hostns.egress_conf_path(10001)
    sh.write_atomic(
        path, json.dumps({"vni": 10001, "routes": ["10.42.0.1/32", "0.0.0.0/0"]})
    )
    calls = []
    with (
        mock.patch.object(sh, "run", side_effect=_two_bridge_run(calls=calls)),
        mock.patch.object(hostns, "link_in_ns", return_value=None),
    ):
        hostns.ensure_vni_egress(10001, EGRESS_DHCP, ["65001:10001"])
    assert any("link" in c and "del" in c and "gw10001" in c for c in calls)
    assert any("link" in c and "add" in c and "gw10001" in c for c in calls)


def test_vni_collection_discards_guard_cache_before_same_iteration_reuse(dirs):
    hostns._GUARDED_VNIS.add(10001)
    with mock.patch.object(sh, "run", return_value=""):
        hostns.gc_vni(10001)
    assert 10001 not in hostns._GUARDED_VNIS


@pytest.mark.parametrize("stale_first", [True, False])
@pytest.mark.parametrize("stale_ofport", [-1, 0, ["set", []]])
def test_snapshot_guest_identity_ignores_stale_taps(stale_first, stale_ofport):
    uid = str(sys_uuid.uuid4())
    rows = [
        {"name": "live-tap", "ofport": 7, "external_ids": ["map", [["iface-id", uid]]]},
        {
            "name": "stale-tap",
            "ofport": stale_ofport,
            "external_ids": ["map", [["iface-id", uid]]],
        },
    ]
    if stale_first:
        rows.reverse()
    with mock.patch.object(state, "ovs_rows", return_value=rows):
        assert state.snapshot_plugged_ifaces() == {uid: "live-tap"}


def test_membership_update_preserves_tracked_sessions(dirs):
    rules = [
        {"direction": "ingress", "proto": "tcp", "port": 8080, "remote_identity": 2}
    ]
    with (
        mock.patch.object(sh, "run_flow_bundle") as bundle,
        mock.patch.object(sh, "appctl") as appctl,
    ):
        for identity in (2, 4):
            evpn_flows.ensure_security_group(
                "7",
                42,
                rules,
                "0x123",
                "52:54:00:aa:bb:cc",
                delivery_ofport="9",
                identity=identity,
                sources=["10.42.0.7"],
            )
        appctl.assert_not_called()
        installed = bundle.call_args.args[0]
        established = [
            line
            for line in installed
            if "ct_state=+est+trk" in line and "dl_dst=" in line
        ]
        assert established and all("pkt_mark" not in line for line in established)
        new_connections = [
            line
            for line in installed
            if "ct_state=+new+trk" in line and "dl_dst=" in line
        ]
        assert new_connections and all(
            "pkt_mark=2/2" in line for line in new_connections
        )
        evpn_flows.ensure_security_group(
            "7",
            42,
            [],
            "0x123",
            "52:54:00:aa:bb:cc",
            delivery_ofport="9",
            identity=4,
            sources=["10.42.0.7"],
        )
        appctl.assert_called_once()
        assert appctl.call_args.args[0] == "dpctl/flush-conntrack"


def test_unreadable_nat_does_not_delete_new_owners_route_or_arp():
    with (
        mock.patch.object(hostns, "_iptables_save", return_value=None),
        mock.patch.object(sh, "run", return_value="vni10001\n") as run,
        mock.patch.object(hostns, "delete_fip_arp") as arp,
    ):
        with pytest.raises(RuntimeError, match="NAT"):
            hostns.delete_fip_rules("evpn-fip-old", 10001)
    assert not any("del" in call.args[0] for call in run.call_args_list)
    arp.assert_not_called()


@pytest.mark.parametrize("failed_read", ["vni-routes", "remaining-route"])
def test_unreadable_routes_preserve_fip_arp(failed_read):
    error = subprocess.CalledProcessError(1, "ip route show")
    replies = (
        [error]
        if failed_read == "vni-routes"
        else ["203.0.113.7 via 10.0.0.1\n", error]
    )
    with (
        mock.patch.object(sh, "run", side_effect=replies),
        mock.patch.object(hostns, "delete_fip_arp") as arp,
    ):
        with pytest.raises(subprocess.CalledProcessError):
            hostns.release_fips(10001, keep=set())
    arp.assert_not_called()


def test_fip_arp_cleanup_retries_before_releasing_its_route():
    _, _, tr_ns = hostns.egress_transfer(10001)
    routed, proxied, attempts = True, True, 0

    def run(cmd):
        nonlocal routed
        if cmd[1:3] == ["route", "show"]:
            return "203.0.113.7 via %s\n" % tr_ns if routed else ""
        if cmd[1:3] == ["route", "del"]:
            routed = False
        return ""

    def delete_arp(_):
        nonlocal proxied, attempts
        attempts += 1
        if attempts == 1:
            raise subprocess.CalledProcessError(1, "ip neigh del proxy")
        proxied = False

    with (
        mock.patch.object(sh, "run", side_effect=run),
        mock.patch.object(hostns, "delete_fip_arp", side_effect=delete_arp),
    ):
        with pytest.raises(subprocess.CalledProcessError):
            hostns.release_fips(10001, keep=set())
        hostns.release_fips(10001, keep=set())
    assert not routed and not proxied and attempts == 2


def test_old_vni_cleanup_preserves_new_vni_fip_route_and_arp():
    _, _, old_next_hop = hostns.egress_transfer(10001)
    _, _, new_next_hop = hostns.egress_transfer(10002)
    with (
        mock.patch.object(
            sh,
            "run",
            side_effect=[
                "203.0.113.7 via %s\n" % old_next_hop,
                "203.0.113.7 via %s\n" % new_next_hop,
                "",
            ],
        ) as run,
        mock.patch.object(hostns, "delete_fip_arp") as arp,
    ):
        hostns.release_fips(10001, keep=set())
    arp.assert_not_called()
    assert run.call_args.args[0] == [
        base.IP_BIN,
        "route",
        "del",
        "203.0.113.7/32",
        "via",
        old_next_hop,
    ]


def test_vxlan_fastpath_ips_requires_all_four_rules():
    raw_full = (
        "-A PREROUTING -d 10.77.0.11/32 -p udp -m udp --dport 4789 "
        "-m comment --comment evpn-vxlan-fastpath -j CT --notrack\n"
        "-A OUTPUT -s 10.77.0.11/32 -p udp -m udp --dport 4789 "
        "-m comment --comment evpn-vxlan-fastpath -j NOTRACK\n"
    )
    filter_full = (
        "-A INPUT -d 10.77.0.11/32 -p udp -m udp --dport 4789 "
        "-m comment --comment evpn-vxlan-fastpath -j ACCEPT\n"
        "-A OUTPUT -s 10.77.0.11/32 -p udp -m udp --dport 4789 "
        "-m comment --comment evpn-vxlan-fastpath -j ACCEPT\n"
    )

    def _run_full(cmd):
        return raw_full if "raw" in cmd else filter_full

    with mock.patch.object(sh, "run", side_effect=_run_full):
        assert hostns.vxlan_fastpath_ips() == {"10.77.0.11"}

    # Missing filter OUTPUT -> not counted as installed
    filter_partial = (
        "-A INPUT -d 10.77.0.11/32 -p udp -m udp --dport 4789 "
        "-m comment --comment evpn-vxlan-fastpath -j ACCEPT\n"
    )
    with mock.patch.object(
        sh, "run", side_effect=lambda c: raw_full if "raw" in c else filter_partial
    ):
        assert hostns.vxlan_fastpath_ips() == set()

    # Unreadable iptables-save -> None (never reported as drift)
    with mock.patch.object(
        sh, "run", side_effect=subprocess.CalledProcessError(1, ["iptables-save"])
    ):
        assert hostns.vxlan_fastpath_ips() is None


def test_egress_exp_rt_distinguishes_different_underlay_slash16_and_vni_mod32768():
    def run_for(ip):
        def run(cmd):
            if cmd[0] == base.IP_BIN and "route" in cmd:
                return json.dumps([{"prefsrc": ip}])
            return ""

        return run

    with mock.patch.object(sh, "run", side_effect=run_for("10.21.0.1")):
        rt_a = hostns.egress_exp_rt("65001", 10000)
        rt_vni_shifted = hostns.egress_exp_rt("65001", 10000 + 32768)
    with mock.patch.object(sh, "run", side_effect=run_for("10.22.0.1")):
        rt_b = hostns.egress_exp_rt("65001", 10000)
    assert rt_a != rt_b
    assert rt_a != rt_vni_shifted
    for rt in (rt_a, rt_b, rt_vni_shifted):
        num = int(rt.split(":")[1])
        assert 0x80000000 <= num < 2**32


def test_egress_ofport_request_avoids_mod10000_collision():
    preferred = base.EGRESS_OFPORT_BASE + (10005 % 10000)
    with mock.patch.object(sh, "run", side_effect=lambda c: f"1\n2\n{preferred}\n"):
        chosen = hostns.egress_ofport_request(20005)
    assert chosen != preferred
    assert chosen == preferred + 1
