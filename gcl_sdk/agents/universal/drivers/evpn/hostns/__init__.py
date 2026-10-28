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

# Cycle-scoped caches populated by EvpnAgentCapabilityDriver.start/finish.
_NF_PORTS: dict | None = None
_GUARDED_VNIS: set = set()
_CLIENTS: dict | None = None
_EGRESS_DEMANDS: dict | None = None

from gcl_sdk.agents.universal.drivers.evpn.hostns.egress import *  # noqa: E402, F401, F403
from gcl_sdk.agents.universal.drivers.evpn.hostns.fip import *  # noqa: E402, F401, F403
from gcl_sdk.agents.universal.drivers.evpn.hostns.firewall import *  # noqa: E402, F401, F403
from gcl_sdk.agents.universal.drivers.evpn.hostns.ns import *  # noqa: E402, F401, F403
from gcl_sdk.agents.universal.drivers.evpn.hostns.ns import _VLAN_CURSOR_KEY  # noqa: E402, F401
from gcl_sdk.agents.universal.drivers.evpn.hostns.ns import _vlan_map  # noqa: E402, F401
from gcl_sdk.agents.universal.drivers.evpn.hostns.egress import _egress_demand  # noqa: E402, F401
from gcl_sdk.agents.universal.drivers.evpn.hostns.ns import _iptables_save  # noqa: E402, F401
from gcl_sdk.agents.universal.drivers.evpn.hostns.egress import _sync_egress_gateways  # noqa: E402, F401
from gcl_sdk.agents.universal.drivers.evpn.hostns.firewall import _flat_rule_key  # noqa: E402, F401
