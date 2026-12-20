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


"""Host-side Linux networking for the EVPN data plane (netns, firewall, egress, FIP)."""

from gcl_sdk.agents.universal.drivers.evpn.hostns import egress
from gcl_sdk.agents.universal.drivers.evpn.hostns import fip
from gcl_sdk.agents.universal.drivers.evpn.hostns import firewall
from gcl_sdk.agents.universal.drivers.evpn.hostns import ns

# Cycle-scoped caches populated by EvpnAgentCapabilityDriver.start/finish.
_NF_PORTS: dict | None = None
_GUARDED_VNIS: set = set()
_CLIENTS: dict | None = None
_EGRESS_DEMANDS: dict | None = None

egress_leg = egress.egress_leg
client_conf = egress.client_conf
egress_conf_path = egress.egress_conf_path
egress_leg_plugged = egress.egress_leg_plugged
egress_transfer = egress.egress_transfer
egress_exp_rt = egress.egress_exp_rt
egress_ofport_request = egress.egress_ofport_request
egress_port_path = egress.egress_port_path
_egress_demand = egress._egress_demand
forget_egress_port = egress.forget_egress_port
_sync_egress_gateways = egress._sync_egress_gateways
ensure_vni_egress = egress.ensure_vni_egress
vni_in_use = egress.vni_in_use
record_client = egress.record_client
gc_vni_egress = egress.gc_vni_egress
remove_egress_links = egress.remove_egress_links
gc_vni = egress.gc_vni
gc_guest = egress.gc_guest

fip_tag = fip.fip_tag
fip_link = fip.fip_link
ensure_fip_arp = fip.ensure_fip_arp
announce_fip = fip.announce_fip
proxied_fips = fip.proxied_fips
delete_fip_arp = fip.delete_fip_arp
fip_rules = fip.fip_rules
fip_mappings = fip.fip_mappings
delete_fip_rules = fip.delete_fip_rules
release_unclaimed_fips = fip.release_unclaimed_fips
release_fips = fip.release_fips
ensure_fip_root = fip.ensure_fip_root
ensure_fip_nat = fip.ensure_fip_nat

host_addresses = firewall.host_addresses
FABRIC_GUARD_TAG = firewall.FABRIC_GUARD_TAG
TRANSFER_FORWARD_TAG = firewall.TRANSFER_FORWARD_TAG
PUBLISHED_TAG = firewall.PUBLISHED_TAG
VXLAN_FASTPATH_TAG = firewall.VXLAN_FASTPATH_TAG
published_addresses = firewall.published_addresses
set_published_addresses = firewall.set_published_addresses
published_spec = firewall.published_spec
ensure_published_reachable = firewall.ensure_published_reachable
vnis_on_host = firewall.vnis_on_host
published_is_installed = firewall.published_is_installed
INTERNAL_SPACE = firewall.INTERNAL_SPACE
FABRIC_PORTS = firewall.FABRIC_PORTS
normalized_prefix = firewall.normalized_prefix
guard_key = firewall.guard_key
transfer_net = firewall.transfer_net
connected_prefixes = firewall.connected_prefixes
internal_destinations = firewall.internal_destinations
ensure_transfer_forwarding = firewall.ensure_transfer_forwarding
ensure_fabric_guard = firewall.ensure_fabric_guard
FLAT_CHAIN = firewall.FLAT_CHAIN
normalize_egress_policy = firewall.normalize_egress_policy
egress_policy = firewall.egress_policy
set_egress_policy = firewall.set_egress_policy
_flat_rule_key = firewall._flat_rule_key
flat_policy_is_installed = firewall.flat_policy_is_installed
ensure_flat_policy = firewall.ensure_flat_policy
forwarded_vnis = firewall.forwarded_vnis
ensure_vxlan_fastpath = firewall.ensure_vxlan_fastpath
delete_vxlan_fastpath = firewall.delete_vxlan_fastpath
vxlan_fastpath_ips = firewall.vxlan_fastpath_ips

_iptables_save = ns._iptables_save
saved_rules = ns.saved_rules
iptables = ns.iptables
iptables_cmd = ns.iptables_cmd
ensure_rule = ns.ensure_rule
_VLAN_CURSOR_KEY = ns._VLAN_CURSOR_KEY
_vlan_map = ns._vlan_map
local_vlan_for_port = ns.local_vlan_for_port
lookup_local_vlan = ns.lookup_local_vlan
release_local_vlan = ns.release_local_vlan
vni_ns = ns.vni_ns
nf_port = ns.nf_port
ensure_vni_ns = ns.ensure_vni_ns
netns_names = ns.netns_names
link_in_ns = ns.link_in_ns
nf_vlan_key = ns.nf_vlan_key
NF_GUARD_TAG = ns.NF_GUARD_TAG
nf_guard_rule = ns.nf_guard_rule
ensure_nf_guard = ns.ensure_nf_guard
nf_guarded = ns.nf_guarded
ensure_vni_nf_port = ns.ensure_vni_nf_port
GUEST_ROUTE_TABLE = ns.GUEST_ROUTE_TABLE
GUEST_ROUTE_RULE_PRIORITY = ns.GUEST_ROUTE_RULE_PRIORITY
ensure_metadata_route_rule = ns.ensure_metadata_route_rule
ensure_guest_neighbour = ns.ensure_guest_neighbour
