#    Copyright 2025 Genesis Corporation.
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

import enum
import functools
import logging
import operator
import os
import time
import typing as tp
import uuid as sys_uuid
from xml.dom import minidom

# It's more efficient to use ElementTree than minidom
from xml.etree import ElementTree as ET

import libvirt

from gcl_sdk.agents.universal.drivers import pool as pool_base
from gcl_sdk.infra import constants as ic

ImageFormatType = tp.Literal["raw", "qcow2"]
NetworkType = tp.Literal["bridge", "network"]

RAWSTOR_VHOST_NUM_QUEUES = 4
RAWSTOR_VHOST_QUEUE_SIZE = 128
MAX_VOLUME_INDEX = 4096
CONSOLE_LOG_DIR = "/var/log/libvirt/qemu"


class StoragePoolType(enum.Enum):
    DIR = "dir"
    ZFS = "zfs"

    @property
    def oversubscription_ratio(self) -> float:
        # FIXME(akremenetsky): Actual these values have to be
        # configurable but it's fine to start with some specific
        # values.
        if self == StoragePoolType.ZFS:
            return 10.0
        elif self == StoragePoolType.DIR:
            return 4.0

        raise ValueError(f"Unknown storage pool type: {self}")

    def volume_name(self, name: str) -> str:
        ext = self.volume_extension()
        if name.endswith(ext):
            return name
        return name + ext

    def legacy_volume_name(self, name: str, machine_uuid: sys_uuid.UUID) -> str:
        """Use only for backward compatibility with old volume naming."""
        ext = self.volume_extension()
        return f"{name}_{machine_uuid}{ext}"

    def volume_extension(self) -> str:
        if self == StoragePoolType.ZFS:
            return ""
        elif self == StoragePoolType.DIR:
            return ".qcow2"

        raise ValueError(f"Unknown storage pool type: {self}")


META_TAG = "genesis:genesis"
META_CPU_TAG = "genesis:vcpu"
META_MEM_TAG = "genesis:mem"
META_IMG_TAG = "genesis:image"
GENESIS_NS = "https://github.com/infraguys"

# Where an overlay port waits until the evpn agent gives it its own VLAN:
# untagged, an OVS port is a trunk of every VLAN on br-int. Outside the
# agent's range (1-4094), so no guest or function port is ever on it.
OVS_PARKING_VLAN = 4095

LOG = logging.getLogger(__name__)


def dry_run_decorator(return_index: int | str = 0):
    """
    Decorator that checks self._dry_run and logs method calls when in dry run mode.

    Args:
        return_index: Index (int) or name (str) of argument to return in dry run mode.
                     Default is 0 (first positional argument).
    """

    def decorator(func: tp.Callable) -> tp.Callable:
        @functools.wraps(func)
        def wrapper(self, *args: tp.Any, **kwargs: tp.Any) -> tp.Any:
            if getattr(self, "_dry_run", False):
                # Log method name and all parameters
                arg_strs = [repr(arg) for arg in args]
                kwarg_strs = [f"{k}={repr(v)}" for k, v in kwargs.items()]
                all_params = ", ".join(arg_strs + kwarg_strs)
                LOG.info("DRY RUN: %s(%s)", func.__name__, all_params)

                # For methods that return non-None values, return the specified argument
                import inspect

                sig = inspect.signature(func)
                # Check if method has a meaningful return annotation (not empty, not None)
                if (
                    sig.return_annotation != inspect.Signature.empty
                    and sig.return_annotation is not None
                ):
                    # Use sig.bind to properly map args/kwargs to parameters
                    bound = sig.bind(self, *args, **kwargs)
                    bound.apply_defaults()

                    # Determine which argument to return
                    if isinstance(return_index, str):
                        # Return argument by name from bound arguments
                        return bound.arguments.get(return_index)
                    elif isinstance(return_index, int):
                        # Get parameter name by index and return from bound arguments
                        param_names = list(sig.parameters.keys())
                        # Skip 'self' parameter (index 0)
                        if 0 <= return_index < len(param_names) - 1:
                            param_name = param_names[return_index + 1]
                            return bound.arguments.get(param_name)
                return None
            else:
                return func(self, *args, **kwargs)

        return wrapper

    return decorator


volume_template = """
<volume>
  <name>{name}</name>
  <capacity>{size}</capacity>
  <allocation>0</allocation>
</volume>
"""


volume_template_with_format = """
<volume>
  <name>{name}</name>
  <capacity>{size}</capacity>
  <allocation>0</allocation>
  <target>
    <format type="{format}"/>
  </target>
</volume>
"""


domain_template = """
<domain type="kvm">
  <metadata>
    <genesis:genesis xmlns:genesis="https://github.com/infraguys">
    </genesis:genesis>
  </metadata>
  <os>
    <type arch="x86_64" machine="q35">hvm</type>
  </os>
  <features>
    <acpi/>
    <apic/>
    <vmport state="off"/>
  </features>
  <cpu mode="host-passthrough"/>
  <clock offset="utc">
    <timer name="rtc" tickpolicy="catchup"/>
    <timer name="pit" tickpolicy="delay"/>
    <timer name="hpet" present="no"/>
  </clock>
  <pm>
    <suspend-to-mem enabled="no"/>
    <suspend-to-disk enabled="no"/>
  </pm>
  <devices>
    <emulator>/usr/bin/qemu-system-x86_64</emulator>
    <controller type="usb" model="qemu-xhci" ports="5"/>
    <controller type="pci" model="pcie-root"/>
    <!-- For hotplug devices -->
    <controller type="pci" model="pcie-root-port"/>
    <controller type="pci" model="pcie-root-port"/>
    <controller type="pci" model="pcie-root-port"/>
    <controller type="pci" model="pcie-root-port"/>
    <controller type="pci" model="pcie-root-port"/>
    <controller type="pci" model="pcie-root-port"/>
    <controller type="pci" model="pcie-root-port"/>
    <controller type="pci" model="pcie-root-port"/>
    <console type="pty"/>
    <channel type="unix">
      <source mode="bind"/>
      <target type="virtio" name="org.qemu.guest_agent.0"/>
    </channel>
    <channel type="spicevmc">
      <target type="virtio" name="com.redhat.spice.0"/>
    </channel>
    <input type="tablet" bus="usb"/>
    <graphics type="spice" port="-1" tlsPort="-1" autoport="yes">
      <image compression="off"/>
    </graphics>
    <video>
      <model type="qxl"/>
    </video>
    <redirdev bus="usb" type="spicevmc"/>
    <memballoon model="virtio"/>
    <rng model="virtio">
      <backend model="random">/dev/urandom</backend>
    </rng>
  </devices>
</domain>
"""


class XMLLibvirtMixin:
    @classmethod
    def add_element(
        cls,
        document: minidom.Document,
        tag_name: str,
        parent: tp.Optional[minidom.Element] = None,
        text: tp.Optional[str] = None,
        **kwargs,
    ) -> None:
        root = parent or document.firstChild
        element = document.createElement(tag_name)

        for name, value in kwargs.items():
            element.setAttribute(name, value)

        if text is not None:
            text_node = document.createTextNode(text)
            element.appendChild(text_node)

        root.appendChild(element)

    @classmethod
    def _remove_direct_children(cls, parent: minidom.Element, tag_name: str) -> None:
        """Remove `parent`'s direct-child elements named `tag_name`.

        getElementsByTagName searches the whole subtree recursively, not
        just direct children - removeChild() raises NotFoundErr if a
        match it returns isn't actually a direct child of the node
        you're calling it on.
        """
        for node in list(parent.childNodes):
            if node.nodeType == node.ELEMENT_NODE and node.tagName == tag_name:
                parent.removeChild(node)

    @classmethod
    def document_set_tag(
        cls,
        document: minidom.Document,
        tag_name: str,
        text: tp.Optional[str] = None,
        meta_tag: tp.Optional[str] = None,
        parent: tp.Optional[minidom.Element] = None,
        **kwargs,
    ) -> None:
        root = parent or document.firstChild
        # Firstly we need to remove the old value
        cls._remove_direct_children(root, tag_name)

        # Also we need to remove the old value from the meta
        if meta_tag is not None:
            meta_node = document.getElementsByTagName(META_TAG)[0]
            cls._remove_direct_children(meta_node, meta_tag)

            # Add the new value
            cls.add_element(document, meta_tag, parent=meta_node, text=text)

        # Set the new value
        cls.add_element(document, tag_name, parent=root, text=text, **kwargs)

    @classmethod
    def document_meta_set_tag(
        cls,
        document: minidom.Document,
        tag: str,
        text: tp.Optional[str] = None,
        **kwargs,
    ) -> None:
        # Remove the old value from the meta
        meta_node = document.getElementsByTagName(META_TAG)[0]
        cls._remove_direct_children(meta_node, tag)

        # Add the new value
        cls.add_element(document, tag, parent=meta_node, text=text, **kwargs)


class XMLLibvirtVolume(XMLLibvirtMixin):
    def __init__(self, volume: libvirt.virStorageVol | str):
        if isinstance(volume, libvirt.virStorageVol):
            self._volume = minidom.parseString(volume.XMLDesc())
        else:
            self._volume = minidom.parseString(volume)

    @property
    def xml(self) -> str:
        return self._volume.toxml()

    @classmethod
    def xml_from_base_template(
        cls, pool: libvirt.virStoragePool, name: str, size: int
    ) -> str:
        pool_xml = ET.fromstring(pool.XMLDesc())
        pool_type = StoragePoolType(pool_xml.get("type"))
        if pool_type.value == "zfs":
            return volume_template.format(name=name, size=size)

        return volume_template_with_format.format(
            name=f"{name}.qcow2", size=size, format="qcow2"
        )


class XMLLibvirtInstance(XMLLibvirtMixin):
    def __init__(self, domain: libvirt.virDomain | str):
        if isinstance(domain, libvirt.virDomain):
            self._domain = minidom.parseString(domain.XMLDesc())
        else:
            self._domain = minidom.parseString(domain)

    @property
    def xml(self) -> str:
        return self._domain.toxml()

    @classmethod
    def domain_set_name(cls, domain: minidom.Document, name: str) -> None:
        cls.document_set_tag(domain, "name", text=name)

    @classmethod
    def domain_set_uuid(cls, domain: minidom.Document, uuid: sys_uuid.UUID) -> None:
        cls.document_set_tag(domain, "uuid", text=str(uuid))

    @classmethod
    def domain_set_vcpu(cls, domain: minidom.Document, cores: int) -> None:
        cls.document_set_tag(
            domain,
            "vcpu",
            text=str(cores),
            meta_tag=META_CPU_TAG,
            placement="static",
        )

    @classmethod
    def domain_set_memory(cls, domain: minidom.Document, memory: int) -> None:
        cls.document_set_tag(
            domain,
            "memory",
            text=str(memory),
            meta_tag=META_MEM_TAG,
            unit="MiB",
        )
        cls.document_set_tag(
            domain,
            "currentMemory",
            text=str(memory),
            unit="MiB",
        )

    @classmethod
    def domain_set_shared_memory(cls, domain: minidom.Document) -> None:
        """Back the domain's RAM with shared memory.

        vhost-user devices exchange virtqueues with the guest over shared
        memory - libvirt refuses to attach one ("'vhostuser' requires
        shared memory") unless the domain itself was defined with
        <memoryBacking><access mode="shared"/></memoryBacking>.

        <source type="memfd"/> is required alongside it: without it,
        libvirt still satisfies "shared" by backing the region with a
        plain file under its own memory_backing_dir (defaults to
        /var/lib/libvirt/qemu/ram/, ordinary disk unless the host admin
        happens to have pointed that at tmpfs) - meaning guest RAM would
        be sitting on disk, reclaimable/writeback-able by the host kernel
        like any other file-backed page even with no swap configured.
        memfd keeps the shared region anonymous/in-memory regardless of
        host configuration.
        """
        root = domain.firstChild
        cls._remove_direct_children(root, "memoryBacking")
        memory_backing = domain.createElement("memoryBacking")
        source = domain.createElement("source")
        source.setAttribute("type", "memfd")
        memory_backing.appendChild(source)
        access = domain.createElement("access")
        access.setAttribute("mode", "shared")
        memory_backing.appendChild(access)
        root.appendChild(memory_backing)

    @classmethod
    def domain_set_image(cls, domain: minidom.Document, image: str) -> None:
        cls.document_meta_set_tag(
            domain,
            META_IMG_TAG,
            uri=image,
        )

    @classmethod
    def domain_set_boot(
        cls, domain: minidom.Document, boot: pool_base.BootType
    ) -> None:
        os_element = domain.getElementsByTagName("os")[0]
        cls.document_set_tag(domain, "boot", parent=os_element, dev=boot)

    @classmethod
    def domain_set_console_log(cls, domain: minidom.Document, path: str) -> None:
        console_element = domain.getElementsByTagName("console")[0]
        console_element.setAttribute("type", "pty")

        for node in console_element.getElementsByTagName("log"):
            console_element.removeChild(node)

        cls.add_element(domain, "log", parent=console_element, file=path, append="on")

    @classmethod
    def disk_device_xml(
        cls,
        image_path: str,
        device: str = "vda",
        bus: str = "virtio",
    ) -> str:
        driver_options = {}
        if image_path.startswith("/dev/zvol/"):
            base_xml = "<disk type='block' device='disk'></disk>"
            image_format = "raw"
            document = minidom.parseString(base_xml)
            cls.document_set_tag(document, "source", dev=image_path)
            driver_options = {"cache": "none", "error_policy": "enospace"}
        else:
            base_xml = "<disk type='file' device='disk'></disk>"
            image_format = "qcow2"
            document = minidom.parseString(base_xml)
            cls.document_set_tag(document, "source", file=image_path)

        cls.document_set_tag(document, "target", dev=device, bus=bus)
        cls.document_set_tag(
            document,
            "driver",
            name="qemu",
            type=image_format,
            discard="unmap",  # Support trimming of unused blocks
            **driver_options,
        )

        return document.firstChild.toxml()

    @classmethod
    def domain_add_disk(
        cls,
        domain: minidom.Document,
        image_path: str,
        device: str = "vda",
        bus: str = "virtio",
    ) -> None:
        device_element = domain.getElementsByTagName("devices")[0]
        device_element.appendChild(
            minidom.parseString(cls.disk_device_xml(image_path, device, bus)).firstChild
        )

    @classmethod
    def vhostuser_disk_xml(
        cls,
        socket_path: str,
        device: str = "vdb",
        bus: str = "virtio",
    ) -> str:
        disk = ET.Element("disk", type="vhostuser", device="disk")
        ET.SubElement(
            disk,
            "driver",
            name="qemu",
            queues=str(RAWSTOR_VHOST_NUM_QUEUES),
            queue_size=str(RAWSTOR_VHOST_QUEUE_SIZE),
        )
        source = ET.SubElement(disk, "source", type="unix", path=socket_path)
        ET.SubElement(source, "reconnect", enabled="yes", timeout="5")
        ET.SubElement(disk, "target", dev=device, bus=bus)
        return ET.tostring(disk, encoding="unicode")

    @classmethod
    def domain_add_vhostuser_disk(
        cls,
        domain: minidom.Document,
        socket_path: str,
        device: str = "vdb",
        bus: str = "virtio",
    ) -> None:
        device_element = domain.getElementsByTagName("devices")[0]
        device_element.appendChild(
            minidom.parseString(
                cls.vhostuser_disk_xml(socket_path, device, bus)
            ).firstChild
        )

    @classmethod
    def interface_xml(
        cls,
        iface_type: NetworkType = "network",
        source: tp.Optional[str] = None,
        model: str = "virtio",
        mtu: tp.Optional[int] = 1450,
        mac: tp.Optional[str] = None,
        rom: tp.Optional[str] = None,
        interface_id: tp.Optional[str] = None,
    ) -> str:
        interface = ET.Element("interface", type=iface_type)

        ET.SubElement(interface, "model", type=model)
        if mtu is not None:
            ET.SubElement(interface, "mtu", size=str(mtu))

        if rom is not None:
            ET.SubElement(interface, "rom", bar="on", file=rom)

        mac_address = mac or pool_base.Port.generate_mac()
        ET.SubElement(interface, "mac", address=mac_address)

        if iface_type == "bridge":
            if source is None:
                raise ValueError("Source is required for bridge interface")
            ET.SubElement(interface, "source", bridge=source)
        elif iface_type == "network":
            if source is None:
                raise ValueError("Source is required for network interface")
            ET.SubElement(interface, "source", network=source)
        else:
            raise ValueError(f"Unsupported interface type: {iface_type}")

        # libvirt stamps external_ids:iface-id, which the evpn agent
        # resolves the guest port by.
        if interface_id is not None:
            vport = ET.SubElement(interface, "virtualport", type="openvswitch")
            ET.SubElement(vport, "parameters", interfaceid=interface_id)
            vlan = ET.SubElement(interface, "vlan")
            ET.SubElement(vlan, "tag", id=str(OVS_PARKING_VLAN))

        # No nwfilter here: libvirt refuses a filterref next to an
        # openvswitch virtualport, so port_security is enforced by flows.

        return ET.tostring(interface, encoding="unicode")

    @classmethod
    def domain_add_interface(
        cls,
        domain: minidom.Document,
        iface_type: NetworkType = "network",
        source: tp.Optional[str] = None,
        model: str = "virtio",
        mtu: tp.Optional[int] = 1450,
        mac: tp.Optional[str] = None,
        rom: tp.Optional[str] = None,
        interface_id: tp.Optional[str] = None,
    ) -> None:
        interface_xml = cls.interface_xml(
            iface_type=iface_type,
            source=source,
            model=model,
            mtu=mtu,
            mac=mac,
            rom=rom,
            interface_id=interface_id,
        )
        device_element = domain.getElementsByTagName("devices")[0]
        device_element.appendChild(minidom.parseString(interface_xml).firstChild)

    def set_name(self, name: str) -> None:
        return self.domain_set_name(self._domain, name)

    def set_uuid(self, uuid: sys_uuid.UUID) -> None:
        return self.domain_set_uuid(self._domain, uuid)

    def set_vcpu(self, cores: int) -> None:
        return self.domain_set_vcpu(self._domain, cores)

    def set_memory(self, memory: int) -> None:
        return self.domain_set_memory(self._domain, memory)

    def set_shared_memory(self) -> None:
        return self.domain_set_shared_memory(self._domain)

    def set_image(self, image: tp.Optional[str]) -> None:
        if image is None:
            return
        return self.domain_set_image(self._domain, image)

    def set_boot(self, boot: pool_base.BootType) -> None:
        return self.domain_set_boot(self._domain, boot)

    def set_console_log(self, path: str) -> None:
        return self.domain_set_console_log(self._domain, path)

    def add_disk(
        self,
        image_path: str,
        device: str = "vda",
        bus: str = "virtio",
    ) -> None:
        return self.domain_add_disk(self._domain, image_path, device, bus)

    def add_vhostuser_disk(
        self,
        socket_path: str,
        device: str = "vdb",
        bus: str = "virtio",
    ) -> None:
        return self.domain_add_vhostuser_disk(self._domain, socket_path, device, bus)

    def add_interface(
        self,
        iface_type: NetworkType = "network",
        source: tp.Optional[str] = None,
        model: str = "virtio",
        mtu: tp.Optional[int] = 1450,
        mac: tp.Optional[str] = None,
        rom: tp.Optional[str] = None,
        interface_id: tp.Optional[str] = None,
    ) -> None:
        return self.domain_add_interface(
            self._domain,
            iface_type,
            source,
            model=model,
            rom=rom,
            mtu=mtu,
            mac=mac,
            interface_id=interface_id,
        )


OVS_BRIDGE = "br-int"

# An overlay guest has no TFTP to chain from, only HTTP metadata, which the
# stock ROM cannot fetch; `hypervisors init` downloads this one.
OVERLAY_IPXE_ROM = "/usr/share/qemu/1af41041.rom"


class LibvirtPoolDriver(pool_base.AbstractPoolDriver):
    def __init__(self, pool: pool_base.MachinePool, dry_run: bool = False):
        if pool.driver_spec is None or not isinstance(
            pool.driver_spec, pool_base.LibvirtPoolDriverSpec
        ):
            raise ValueError(
                f"Unsupported driver spec kind: "
                f"{pool.driver_spec.KIND if pool.driver_spec else None!r}"
            )
        self._spec = pool.driver_spec
        self._pool = pool
        # Check if connection string is valid and we can connect
        _ = self._client
        super().__init__(dry_run=dry_run)

    def _iface_args(
        self, port: pool_base.Port, fallback_source: str | None = None
    ) -> dict:
        """Interface parameters for a port.

        On an ovs pool an overlay port goes to br-int with its uuid as
        iface-id; boot/flat ports keep the classic path, where a virtualport
        would break them.
        """
        overlay_source = port.source or self._spec.network
        # Whether the port is an overlay's is what the control plane sent (the
        # agent's port has a placeholder subnet). Absent, the classic path:
        # libvirt fails loudly on a missing network rather than silently
        # plugging the guest into br-int.
        overlay = getattr(port, "overlay", False)
        if self._spec.ovs and overlay_source and overlay:
            return {
                "iface_type": "bridge",
                "source": OVS_BRIDGE,
                "rom": (
                    OVERLAY_IPXE_ROM
                    if os.path.exists(OVERLAY_IPXE_ROM)
                    else self._spec.iface_rom_file
                ),
                # Omit <mtu> on overlay ports so QEMU does not advertise
                # VIRTIO_NET_F_MTU=1500 (which caps guest max_mtu and blocks
                # jumbo DHCP option 26); the EVPN agent raises the host tap.
                "mtu": None,
                "interface_id": str(port.uuid),
            }
        return {
            "iface_type": self._spec.network_type,
            "source": port.source or fallback_source,
            "rom": self._spec.iface_rom_file,
            "mtu": self._spec.iface_mtu,
            "interface_id": None,
        }

    @property
    def _client(self):
        instance = getattr(self, "_client_instance", None)
        # isAlive() doesn't actually ping host (so it's cheap),
        #  but it will return 0 if there were any errors before
        if not instance or not instance.isAlive():
            instance = libvirt.open(self._spec.connection_uri)
            if not instance:
                raise ConnectionError(
                    f"Failed to open libvirt connection: {self._spec.connection_uri}"
                )
            self._client_instance = instance
        return instance

    def _create_domain(self, domain_xml: str) -> libvirt.virDomain:
        virt_domain = self._client.defineXML(domain_xml)
        virt_domain.create()

        # Set the autostart flag to run the domain
        # after hypervisor restart
        virt_domain.setAutostart(True)

        return virt_domain

    def _domain2machine_name(self, name: str) -> str:
        machine_prefix_len = len(self._spec.machine_prefix or "")
        uuid_prefix_len = 9
        return name[machine_prefix_len + uuid_prefix_len :]

    def _machine2domain_name(self, machine: pool_base.Machine) -> str:
        machine_prefix = self._spec.machine_prefix or ""
        uuid_prefix = str(machine.uuid)[:8] + "-"
        return f"{machine_prefix}{uuid_prefix}{str(machine.name)}"

    def _console_log_path(self, machine: pool_base.Machine) -> str:
        return f"{CONSOLE_LOG_DIR}/{self._machine2domain_name(machine)}.console.log"

    @staticmethod
    def _domain_power_state(domain: libvirt.virDomain) -> pool_base.PowerState:
        state, _ = domain.state()
        if state in (libvirt.VIR_DOMAIN_RUNNING, libvirt.VIR_DOMAIN_BLOCKED):
            return pool_base.PowerState.ON
        if state == libvirt.VIR_DOMAIN_SHUTOFF:
            return pool_base.PowerState.OFF
        # Shutting down, paused, crashed, suspended and so on
        return pool_base.PowerState.UNKNOWN

    def _domain2machine(
        self, domain: libvirt.virDomain, element: tp.Optional[ET.Element] = None
    ) -> tp.Tuple[pool_base.Machine, tp.Tuple[pool_base.Port, ...]]:
        element = element or ET.fromstring(domain.XMLDesc())

        cores_xml = element.find(f".//{{{GENESIS_NS}}}vcpu")
        cores = int(cores_xml.text)
        ram_xml = element.find(f".//{{{GENESIS_NS}}}mem")
        ram = int(ram_xml.text)
        image_el = element.find(f".//{{{GENESIS_NS}}}image")
        image = image_el.get("uri") if image_el is not None else None

        # Determine the boot device. For the backward compatibility
        # the disk boot device is considered if such option is present
        # in the XML and not matter which order it has.
        boot = pool_base.BootAlternative.network.value
        for boot_el in element.findall(".//os/boot"):
            boot = boot_el.get("dev")
            if pool_base.BootAlternative.hd0.value.startswith(boot):
                boot = pool_base.BootAlternative.hd0.value
                break

        machine_uuid = sys_uuid.UUID(domain.UUIDString())

        # Extract network interfaces as ports
        ports = []
        for iface in element.findall(".//devices/interface"):
            mac_el = iface.find("mac")
            source_el = iface.find("source")
            mac = mac_el.get("address")
            # Overlay ports of an ovs pool are bridge interfaces (br-int),
            # so the source lives in the "bridge" attribute.
            source = source_el.get(self._spec.network_type) or source_el.get("bridge")

            if not mac or not source:
                raise ValueError(f"Interface {iface} has no mac or source")

            ports.append(
                pool_base.Port(
                    uuid=sys_uuid.UUID("00000000-0000-0000-0000-000000000000"),
                    machine=machine_uuid,
                    mac=mac,
                    project_id=pool_base.SYSTEM_PROJECT_ID,
                    source=source,
                    status=pool_base.PortStatus.ACTIVE.value,
                )
            )

        machine = pool_base.Machine(
            uuid=machine_uuid,
            name=self._domain2machine_name(domain.name()),
            machine_type=pool_base.NodeType.VM.value,
            cores=cores,
            ram=ram,
            image=image,
            # TODO(akremenetsky): Form status from domain state
            status=pool_base.MachineStatus.ACTIVE.value,
            power_state=self._domain_power_state(domain).value,
            # These fields don't make sense for data plane entities
            pool=self._pool.uuid,
            project_id=pool_base.SYSTEM_PROJECT_ID,
            boot=boot,
        )

        return machine, tuple(ports)

    def _vir_volume_name(
        self,
        storage_pool: libvirt.virStoragePool,
        volume: pool_base.MachineVolume,
    ) -> str:
        pool_xml = ET.fromstring(storage_pool.XMLDesc())
        pool_type = StoragePoolType(pool_xml.get("type"))

        return pool_type.volume_name(volume.name)

    def _volume_name(self, volume: libvirt.virStorageVol) -> str:
        return volume.name()[:36]

    def _vir_volume2machine_volume(
        self,
        volume: libvirt.virStorageVol,
        machine_uuid: tp.Optional[sys_uuid.UUID] = None,
        index: tp.Optional[int] = None,
        storage_pool: tp.Optional[str] = None,
    ) -> pool_base.MachineVolume:
        index = index if index is not None else MAX_VOLUME_INDEX

        volume_name = self._volume_name(volume)
        volume_uuid = sys_uuid.UUID(volume_name)
        info = volume.info()

        return pool_base.MachineVolume(
            uuid=volume_uuid,
            machine=machine_uuid,
            name=volume_name,
            project_id=pool_base.SYSTEM_PROJECT_ID,
            size=info[1] >> 30,  # in GB
            index=index,
            status=pool_base.VolumeStatus.ACTIVE.value,
            storage_pool=storage_pool,
        )

    def _list_interfaces(self, machine: pool_base.Machine) -> tp.List[pool_base.Port]:
        """List all interfaces of the machine."""
        domain = self._client.lookupByUUIDString(str(machine.uuid))
        element = ET.fromstring(domain.XMLDesc())

        # Extract network interfaces as ports
        ports = []
        for iface in element.findall(".//devices/interface"):
            mac_el = iface.find("mac")
            source_el = iface.find("source")
            mac = mac_el.get("address")
            # Overlay ports of an ovs pool are bridge interfaces (br-int),
            # so the source lives in the "bridge" attribute.
            source = source_el.get(self._spec.network_type) or source_el.get("bridge")

            if not mac or not source:
                raise ValueError(f"Interface {iface} has no mac or source")

            parameters = iface.find("virtualport[@type='openvswitch']/parameters")
            interface_id = (
                parameters.get("interfaceid") if parameters is not None else None
            )
            port = pool_base.Port(
                uuid=sys_uuid.UUID(interface_id)
                if interface_id
                else sys_uuid.UUID(int=0),
                machine=machine.uuid,
                mac=mac,
                project_id=pool_base.SYSTEM_PROJECT_ID,
                source=source,
                status=pool_base.PortStatus.ACTIVE.value,
            )
            port.overlay = interface_id is not None
            ports.append(port)

        return ports

    def _volume_attachments(
        self,
        domains: tp.Collection[tp.Tuple[libvirt.virDomain, ET.Element]],
        volumes: tp.Collection[libvirt.virStorageVol],
    ) -> tp.Dict[libvirt.virStorageVol, tp.Optional[tp.Tuple[libvirt.virDomain, int]]]:
        result = {v: None for v in volumes}
        path_map = {v.path(): v for v in volumes}

        for domain, root in domains:
            idx = 0
            for disk in root.findall(".//devices/disk"):
                if disk.get("device") != "disk":
                    continue

                # Count all disks in domain order, even those on another pool.
                disk_index = idx
                idx += 1
                # `volumes` only ever holds this storage pool's own volumes
                # (get_pool_info() etc. populate it via
                # storagePoolLookupByName().listAllVolumes()), so a disk
                # of any other type (e.g. "vhostuser", rawstor's own)
                # still counts toward idx, just never matches one.
                if disk.get("type") not in ("file", "block"):
                    continue

                source = disk.find("source")
                if source is None:
                    LOG.warning("Unable to detect source for %s", ET.tostring(disk))
                    continue

                path = source.get("file") or source.get("dev")
                if path is None:
                    LOG.warning("Unable to detect path for %s", ET.tostring(disk))
                    continue

                volume = path_map.get(path)
                if volume is None:
                    LOG.debug("Unable to detect volume for path: %s", path)
                    continue

                result[volume] = (domain, disk_index)

        return result

    def _list_volumes(
        self,
        domains: tp.Collection[tp.Tuple[libvirt.virDomain, ET.Element]],
        volumes: tp.Collection[libvirt.virStorageVol],
        storage_pool: tp.Optional[str] = None,
    ) -> tp.List[pool_base.MachineVolume]:
        attachments = self._volume_attachments(domains, volumes)
        result = []

        for volume, attach_info in attachments.items():
            domain, idx = attach_info if attach_info else (None, None)
            machine_uuid = (
                None if domain is None else sys_uuid.UUID(domain.UUIDString())
            )
            try:
                result.append(
                    self._vir_volume2machine_volume(
                        volume, machine_uuid, index=idx, storage_pool=storage_pool
                    )
                )
            except Exception:
                LOG.debug("Failed to parse volume %s", volume.name())

        return result

    def _list_machines(
        self,
        domains: tp.Collection[tp.Tuple[libvirt.virDomain, tp.Optional[ET.Element]]],
    ) -> tp.List[tp.Tuple[pool_base.Machine, tp.Tuple[pool_base.Port, ...]]]:
        """Return machine list from data plane."""
        # If the filter prefix is not set, return all domains
        if not self._spec.machine_prefix:
            machines = [self._domain2machine(d, e) for d, e in domains]
            LOG.debug("Machines: %s", machines)
            return machines

        # Otherwise, filter domains by the prefix
        machines = []
        for d, e in domains:
            if d.name().startswith(self._spec.machine_prefix):
                machines.append(self._domain2machine(d, e))

        LOG.debug("Machines: %s", machines)
        return machines

    def _fill_thin_storage_pool(
        self,
        empty_pool: pool_base.ThinStoragePool,
        volumes: tp.Collection[pool_base.MachineVolume],
    ) -> pool_base.ThinStoragePool:
        """List storage pools."""
        for volume in volumes:
            empty_pool.allocate_capacity(volume.size)

        empty_pool.oversubscription_ratio = StoragePoolType(
            empty_pool.pool_type
        ).oversubscription_ratio

        return empty_pool

    def _find_attached_volume_element(
        self, domain: ET.Element, volume: pool_base.MachineVolume
    ) -> tp.Optional[ET.Element]:
        # Check the volume is attached to the domain
        for disk in domain.find("devices").findall("disk"):
            # `volume` is a storage-pool volume -- a disk of any other type
            # (e.g. "vhostuser", rawstor's own) was never going to be it.
            if disk.get("type") not in ("file", "block"):
                continue

            # Check source and path
            source_node = disk.find("source")
            if source_node is None:
                LOG.debug("No source for disk %s", disk)
                continue

            path = source_node.get("file") or source_node.get("dev")
            if not path:
                LOG.debug("No path for disk %s", disk)
                continue

            # FIXME(akremenetsky): Check volume name in path. We can check by
            # name as the name is actual UUID of the volume.
            if volume.name in path:
                return disk

        return None

    def _is_legacy_domain(self, domain: ET.Element) -> bool:
        """Determine if a domain uses legacy disk configuration."""

        for disk in domain.findall(".//devices/disk"):
            if disk.get("device") != "disk":
                continue

            # The legacy naming convention below only ever applied to
            # storage-pool-backed (file/block) volumes -- a disk of any
            # other type (e.g. "vhostuser", rawstor's own) was never going
            # to follow it, so it can't tell us anything about legacy-ness
            # either way.
            if disk.get("type") not in ("file", "block"):
                continue

            source = disk.find("source")
            if source is None:
                LOG.warning("Unable to detect source for %s", ET.tostring(disk))
                continue

            path = source.get("file") or source.get("dev")
            if path is None:
                LOG.warning("Unable to detect path for %s", ET.tostring(disk))
                continue

            # Legacy volume name format is:
            # <volume_uuid>_<machine_uuid>[suffix]?
            name = path.split("/")[-1]
            try:
                vol, machine = name.split("_")
                sys_uuid.UUID(vol)
                sys_uuid.UUID(machine[:36])
                return True
            except Exception:
                return False

        return False

    def _storage_pool_names(self) -> tp.List[str]:
        """Names of all storage pools configured for this driver.

        `storage_pool` is either a single pool name (str, e.g. plain
        "libvirt" driver specs) or a list of named, individually
        tier/ephemeral-tagged pools (e.g. ExordosLocalHyperDriverSpec).
        """
        storage_pool = self._spec.storage_pool
        if isinstance(storage_pool, list):
            return [entry["name"] for entry in storage_pool]
        return [storage_pool] if storage_pool else []

    def _storage_pool_name_for(self, volume: pool_base.MachineVolume) -> str:
        """Name of the storage pool a specific volume lives/will live on."""
        storage_pool = self._spec.storage_pool
        if not isinstance(storage_pool, list):
            return storage_pool

        if volume.storage_pool is not None:
            return volume.storage_pool

        # No pool chosen (e.g. volume built outside the scheduler) - fall
        # back to the sole configured pool, same as a single-pool spec.
        names = self._storage_pool_names()
        if len(names) == 1:
            return names[0]

        raise ValueError(
            f"Volume {volume.uuid} has no storage pool assigned and "
            f"{len(names)} storage pools are configured"
        )

    def _storage_pool_attributes(self, name: str) -> tp.Tuple[str, bool]:
        """(tier, ephemeral) attributes for a named storage pool."""
        storage_pool = self._spec.storage_pool
        if not isinstance(storage_pool, list):
            # A single implicit pool has fixed default attributes.
            return ic.DiskTier.WARM.value, True

        for entry in storage_pool:
            if entry["name"] == name:
                return (
                    entry.get("tier", ic.DiskTier.WARM.value),
                    entry.get("ephemeral", True),
                )

        raise ValueError(f"Unknown storage pool {name!r}")

    def get_pool_info(self) -> pool_base.MachinePool:
        """Get pool info."""
        info = self._client.getInfo()
        return pool_base.MachinePool(
            driver_spec=self._spec,
            all_cores=info[2],
            all_ram=info[1],
        )

    def _domains_with_xml(
        self,
    ) -> tp.Tuple[tp.Tuple[libvirt.virDomain, ET.Element], ...]:
        return tuple(
            (d, ET.fromstring(d.XMLDesc())) for d in self._client.listAllDomains()
        )

    def list_pool_resources(
        self,
    ) -> tp.Tuple[
        pool_base.MachinePool,
        tp.Collection[pool_base.AbstractStoragePool],
        tp.Collection[tp.Tuple[pool_base.Machine, tp.Tuple[pool_base.Port, ...]]],
        tp.Collection[pool_base.MachineVolume],
    ]:
        pool = self.get_pool_info()
        domains = self._domains_with_xml()
        machines = self._list_machines(domains)

        storage_pools, volumes = self._list_local_storage(domains)
        return pool, storage_pools, machines, volumes

    def _list_local_storage(self, domains):
        storage_pools = []
        volumes = []
        for name in self._storage_pool_names():
            vir_storage_pool = self._client.storagePoolLookupByName(name)
            pool_volumes = self._list_volumes(
                domains, vir_storage_pool.listAllVolumes(), storage_pool=name
            )
            volumes.extend(pool_volumes)

            storage_pool_element = ET.fromstring(vir_storage_pool.XMLDesc())
            pool_type = storage_pool_element.get("type")
            tier, ephemeral = self._storage_pool_attributes(name)

            info = vir_storage_pool.info()
            thin_pool = pool_base.ThinStoragePool(
                uuid=sys_uuid.UUID(vir_storage_pool.UUIDString()),
                name=vir_storage_pool.name(),
                capacity_usable=info[1] >> 30,  # GB
                available_actual=info[3] >> 30,  # GB
                pool_type=pool_type,
                tier=tier,
                ephemeral=ephemeral,
            )
            self._fill_thin_storage_pool(thin_pool, pool_volumes)
            storage_pools.append(thin_pool)

        return tuple(storage_pools), volumes

    def _list_local_volumes(
        self,
        domains: tp.Collection[tp.Tuple[libvirt.virDomain, ET.Element]],
    ) -> tp.List[pool_base.MachineVolume]:
        volumes = []
        for name in self._storage_pool_names():
            storage_pool = self._client.storagePoolLookupByName(name)
            volumes.extend(
                self._list_volumes(
                    domains, storage_pool.listAllVolumes(), storage_pool=name
                )
            )
        return volumes

    def list_volumes(
        self, machine: tp.Optional[pool_base.Machine] = None
    ) -> tp.Iterable[pool_base.MachineVolume]:
        volumes = self._list_local_volumes(self._domains_with_xml())

        if machine is None:
            return volumes

        # Return volumes sorted by index for specific machine.
        # Otherwise volumes can be shuffled during machine recreation.
        machine_volumes = [v for v in volumes if v.machine == machine.uuid]
        machine_volumes.sort(key=operator.attrgetter("index"))
        return machine_volumes

    def get_volume(self, volume: sys_uuid.UUID) -> pool_base.MachineVolume:
        for name in self._storage_pool_names():
            storage_pool = self._client.storagePoolLookupByName(name)
            pool_xml = ET.fromstring(storage_pool.XMLDesc())
            pool_type = StoragePoolType(pool_xml.get("type"))
            vol_name = pool_type.volume_name(str(volume))

            # Firstly try the name directly
            try:
                vir_volume = storage_pool.storageVolLookupByName(vol_name)
                # Explicitly pass None as the machine UUID
                return self._vir_volume2machine_volume(
                    vir_volume, None, storage_pool=name
                )
            except libvirt.libvirtError as e:
                if e.get_error_code() != libvirt.VIR_ERR_NO_STORAGE_VOL:
                    raise

            # If the volume is not found, perhaps it has a legacy name format
            for v in storage_pool.listAllVolumes():
                if v.name().startswith(str(volume)):
                    return self._vir_volume2machine_volume(v, None, storage_pool=name)

        raise pool_base.VolumeNotFoundError(volume=volume)

    @dry_run_decorator()
    def create_volume(self, volume: pool_base.MachineVolume) -> pool_base.MachineVolume:
        storage_pool = self._client.storagePoolLookupByName(
            self._storage_pool_name_for(volume)
        )

        # TODO(akremenetsky): Rework `xml_from_base_template` to use
        # the correct name format
        volume_xml = XMLLibvirtVolume.xml_from_base_template(
            storage_pool, volume.name, volume.size << 30
        )

        try:
            storage_pool.createXML(volume_xml)
        except libvirt.libvirtError as e:
            if e.get_error_code() == libvirt.VIR_ERR_STORAGE_VOL_EXIST:
                raise pool_base.VolumeAlreadyExistsError(volume=volume.uuid)
            raise

        # If no error the volume is ready
        volume.status = pool_base.VolumeStatus.ACTIVE.value

        # Workaround until https://gitlab.com/libvirt/libvirt/-/commit/29f3c67837cc10dca3023f0bfd50414244c1bbc3
        pool_xml = ET.fromstring(storage_pool.XMLDesc())
        pool_type = StoragePoolType(pool_xml.get("type"))
        if pool_type.value == "zfs":
            if storage_pool.isActive():
                storage_pool.refresh()
                LOG.warning(
                    "Due to libvirt<12.4 bug, ZFS storage pool was explicitly refreshed."
                )

        LOG.debug("The volume %s has been created", volume.uuid)
        return volume

    @dry_run_decorator()
    def delete_volume(self, volume: pool_base.MachineVolume) -> None:
        storage_pool = self._client.storagePoolLookupByName(
            self._storage_pool_name_for(volume)
        )
        name = self._vir_volume_name(storage_pool, volume)

        try:
            v = storage_pool.storageVolLookupByName(name)
        except libvirt.libvirtError:
            LOG.exception("The volume %s has not been found:", volume.uuid)
            return

        try:
            v.wipe()
        except libvirt.libvirtError as e:
            # Some backends don't need wiping, for ex. ZFS
            if e.get_error_code() != libvirt.VIR_ERR_NO_SUPPORT:
                raise
        max_iters = 20
        for i in range(max_iters + 1):
            try:
                v.delete()
            except libvirt.libvirtError:
                if i == max_iters:
                    raise
                # Volume may be busy, just wait a little bit
                time.sleep(0.05)
            else:
                break
        LOG.debug("The volume %s has been deleted", v.name())
        return

    @dry_run_decorator()
    def attach_volume(self, volume: pool_base.MachineVolume) -> None:
        """Attach the volume."""
        if volume.machine is None:
            raise ValueError("Cannot attach volume without machine")

        # Lookup domain by machine UUID
        try:
            domain = self._client.lookupByUUIDString(str(volume.machine))
        except libvirt.libvirtError as e:
            if e.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN:
                raise pool_base.MachineNotFoundError(machine=volume.machine)
            raise

        domain_xml = domain.XMLDesc()
        domain_element = ET.fromstring(domain_xml)

        # Check the volume isn't attached to the machine
        # FIXME(akremenetsky): Use the simplest check by UUID
        # FIXME(akremenetsky): Check volume name in path. We can check by
        # name as the name is actual UUID of the volume.
        disks = domain_element.find("devices").findall("disk")
        for disk in disks:
            if bytes(volume.name, "utf-8") in ET.tostring(disk):
                raise pool_base.VolumeAlreadyAttachedError(
                    volume=volume.uuid, machine=volume.machine
                )

        # Lookup storage pool and volume
        storage_pool = self._client.storagePoolLookupByName(
            self._storage_pool_name_for(volume)
        )
        volume_name = self._vir_volume_name(storage_pool, volume)

        try:
            vir_volume = storage_pool.storageVolLookupByName(volume_name)
        except libvirt.libvirtError as e:
            if e.get_error_code() == libvirt.VIR_ERR_NO_STORAGE_VOL:
                raise pool_base.VolumeNotFoundError(volume=volume.uuid)
            raise

        # Detect the image path
        image_path = vir_volume.path()

        # Detect next device name from domain XML
        devices = len(domain_element.find("devices").findall("disk"))
        device_name = "vd" + chr(ord("a") + devices)

        disk_xml = XMLLibvirtInstance.disk_device_xml(image_path, device_name)

        # Attach the device both to live domain and persistent config
        flags = libvirt.VIR_DOMAIN_AFFECT_LIVE | libvirt.VIR_DOMAIN_AFFECT_CONFIG
        try:
            domain.attachDeviceFlags(disk_xml, flags)
        except libvirt.libvirtError as e:
            # If the disk is already attached or the operation is invalid
            # for the current domain state, treat it as "already attached".
            if e.get_error_code() == libvirt.VIR_ERR_OPERATION_INVALID:
                raise pool_base.VolumeAlreadyAttachedError(
                    volume=volume.uuid,
                    machine=volume.machine,
                )
            raise

    @dry_run_decorator()
    def detach_volume(self, volume: pool_base.MachineVolume) -> None:
        """Detach the volume."""
        if volume.machine is None:
            raise ValueError("Cannot detach volume without machine")

        # Lookup domain by machine UUID
        try:
            domain = self._client.lookupByUUIDString(str(volume.machine))
        except libvirt.libvirtError as e:
            if e.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN:
                raise pool_base.MachineNotFoundError(machine=volume.machine)
            raise

        domain_xml = domain.XMLDesc()
        domain_element = ET.fromstring(domain_xml)

        # Check the volume is attached to the domain
        disk = self._find_attached_volume_element(domain_element, volume)
        if disk is None:
            raise pool_base.VolumeNotAttachedError(
                volume=volume.uuid, machine=volume.machine
            )

        # Detach the device both from live domain and persistent config
        flags = libvirt.VIR_DOMAIN_AFFECT_LIVE | libvirt.VIR_DOMAIN_AFFECT_CONFIG

        try:
            domain.detachDeviceFlags(ET.tostring(disk, "unicode"), flags)
        except libvirt.libvirtError as e:
            # If the disk is already detached or the operation is invalid
            # for the current domain state, treat it as "not attached".
            if e.get_error_code() == libvirt.VIR_ERR_OPERATION_INVALID:
                raise pool_base.VolumeNotAttachedError(
                    volume=volume.uuid,
                    machine=volume.machine,
                )
            raise

    @dry_run_decorator()
    def resize_volume(self, volume: pool_base.MachineVolume) -> None:
        """Resize the volume."""
        storage_pool = self._client.storagePoolLookupByName(
            self._storage_pool_name_for(volume)
        )
        volume_name = self._vir_volume_name(storage_pool, volume)

        try:
            vir_volume = storage_pool.storageVolLookupByName(volume_name)
        except libvirt.libvirtError as e:
            if e.get_error_code() == libvirt.VIR_ERR_NO_STORAGE_VOL:
                raise pool_base.VolumeNotFoundError(volume=volume.uuid)
            raise

        # libvirt expects size in bytes, our size is in GiB
        new_size_bytes = volume.size << 30

        # For safety, do not allow shrinking volumes for now
        info = vir_volume.info()
        current_size_bytes = info[1]
        if new_size_bytes < current_size_bytes:
            raise ValueError("Shrinking volumes is not supported")

        # If the volume is attached and a domain is active use
        # `blockResize`
        while volume.machine is not None:
            domain = self._client.lookupByUUIDString(str(volume.machine))

            # Not active, break
            if domain.isActive() == 0:
                break

            domain_xml = domain.XMLDesc()
            domain_element = ET.fromstring(domain_xml)
            disk = self._find_attached_volume_element(domain_element, volume)
            if disk is None:
                raise pool_base.VolumeNotAttachedError(
                    volume=volume.uuid, machine=volume.machine
                )
            dev = disk.find("target").get("dev")

            pool_xml = ET.fromstring(storage_pool.XMLDesc())
            pool_type = StoragePoolType(pool_xml.get("type"))

            # ZFS zvols are block devices; QEMU cannot grow them directly.
            # Resize the zvol first, then notify the running guest.
            if pool_type == StoragePoolType.ZFS:
                vir_volume.resize(new_size_bytes)

            domain.blockResize(
                dev, new_size_bytes, libvirt.VIR_DOMAIN_BLOCK_RESIZE_BYTES
            )
            return

        # Ordinary resize via qemu-img
        vir_volume.resize(new_size_bytes)

    @dry_run_decorator()
    def attach_port(self, machine: pool_base.Machine, port: pool_base.Port) -> None:
        """Attach the port to the machine."""
        # Lookup domain by machine UUID
        try:
            domain = self._client.lookupByUUIDString(str(machine.uuid))
        except libvirt.libvirtError as e:
            if e.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN:
                raise pool_base.MachineNotFoundError(machine=machine.uuid)
            raise

        # Build interface XML
        interface_xml = XMLLibvirtInstance.interface_xml(
            mac=port.mac,
            **self._iface_args(port, fallback_source=self._spec.iface_source),
        )

        # Attach the interface both to live domain and persistent config
        flags = libvirt.VIR_DOMAIN_AFFECT_CONFIG
        if domain.isActive():
            flags |= libvirt.VIR_DOMAIN_AFFECT_LIVE
        try:
            domain.attachDeviceFlags(interface_xml, flags)
        except libvirt.libvirtError as e:
            if e.get_error_code() == libvirt.VIR_ERR_OPERATION_INVALID:
                raise pool_base.PortAlreadyAttachedError(
                    port=port.uuid,
                    machine=machine.uuid,
                )
            raise

    @dry_run_decorator()
    def detach_port(self, machine: pool_base.Machine, port: pool_base.Port) -> None:
        """Detach the port from the machine."""
        # Lookup domain by machine UUID
        try:
            domain = self._client.lookupByUUIDString(str(machine.uuid))
        except libvirt.libvirtError as e:
            if e.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN:
                raise pool_base.MachineNotFoundError(machine=machine.uuid)
            raise

        domain_xml = domain.XMLDesc()
        domain_element = ET.fromstring(domain_xml)

        # Find the interface with matching MAC address
        devices = domain_element.find("devices")
        interfaces = devices.findall("interface")

        target_interface = None
        for interface in interfaces:
            mac_element = interface.find("mac")
            if mac_element is not None and mac_element.get("address") == port.mac:
                target_interface = interface
                break

        if target_interface is None:
            raise pool_base.PortNotAttachedError(
                port=port.uuid,
                machine=machine.uuid,
            )

        # Detach the interface both from live domain and persistent config
        flags = libvirt.VIR_DOMAIN_AFFECT_CONFIG
        if domain.isActive():
            flags |= libvirt.VIR_DOMAIN_AFFECT_LIVE

        try:
            domain.detachDeviceFlags(ET.tostring(target_interface, "unicode"), flags)
        except libvirt.libvirtError as e:
            if e.get_error_code() == libvirt.VIR_ERR_OPERATION_INVALID:
                raise pool_base.PortNotAttachedError(
                    port=port.uuid,
                    machine=machine.uuid,
                )
            raise

    def list_machines(
        self,
    ) -> tp.List[tp.Tuple[pool_base.Machine, tp.Tuple[pool_base.Port, ...]]]:
        """Return machine list from data plane."""
        domains = self._client.listAllDomains()
        return self._list_machines(tuple((d, None) for d in domains))

    def _add_volumes_to_domain(
        self,
        domain: "XMLLibvirtInstance",
        machine: pool_base.Machine,
        volumes: tp.Iterable[pool_base.MachineVolume],
        legacy_machine: bool = False,
    ) -> None:
        """Add volumes to the domain XML as libvirt-storage-pool-backed disks."""
        pool_info_cache: tp.Dict[str, tp.Tuple["StoragePoolType", str]] = {}
        for i, volume in enumerate(volumes):
            pool_name = self._storage_pool_name_for(volume)
            if pool_name not in pool_info_cache:
                storage_pool = self._client.storagePoolLookupByName(pool_name)
                storage_pool_xml = ET.fromstring(storage_pool.XMLDesc())
                pool_info_cache[pool_name] = (
                    StoragePoolType(storage_pool_xml.get("type")),
                    storage_pool_xml.find("target").find("path").text,
                )
            pool_type, pool_path = pool_info_cache[pool_name]

            if not legacy_machine:
                domain.add_disk(
                    image_path=f"{pool_path}/{pool_type.volume_name(volume.name)}",
                    device="vd" + chr(ord("a") + i),
                    bus="virtio",
                )
            else:
                # TODO(akremenetsky): Remove this snippet one day
                legacy_volume_name = pool_type.legacy_volume_name(
                    volume.name, machine.uuid
                )
                domain.add_disk(
                    image_path=f"{pool_path}/{legacy_volume_name}",
                    device="vd" + chr(ord("a") + i),
                    bus="virtio",
                )

    def create_machine(
        self,
        machine: pool_base.Machine,
        volumes: tp.Iterable[pool_base.MachineVolume],
        ports: tp.Iterable[pool_base.Port],
        legacy_machine: bool = False,
    ) -> tp.Tuple[pool_base.Machine, tp.Tuple[pool_base.Port, ...]]:
        """Create a new LibVirt domain."""
        # NOTE(akremenetsky): Unable to apply the dry_run decorator because of
        # the complex return type
        if self._dry_run:
            return machine, tuple(ports)

        domain = XMLLibvirtInstance(domain_template)

        # Set base characteristics for the domain
        domain.set_uuid(machine.uuid)
        domain.set_name(self._machine2domain_name(machine))
        domain.set_vcpu(machine.cores)
        domain.set_memory(machine.ram)
        domain.set_image(machine.image)
        domain.set_boot(pool_base.BootAlternative[machine.boot].boot_type)
        domain.set_console_log(self._console_log_path(machine))

        for port in ports:
            domain.add_interface(
                mac=port.mac,
                **self._iface_args(port),
            )

        # Add the volumes to the domain
        self._add_volumes_to_domain(domain, machine, volumes, legacy_machine)

        # Create the domain from the XML specification
        domain_spec = domain.xml
        self._create_domain(domain_spec)

        LOG.debug(
            "The domain %s has been created\nDomain spec:\n%s",
            machine.uuid,
            domain_spec,
        )
        return machine, tuple(ports)

    @dry_run_decorator()
    def delete_machine(
        self, machine: pool_base.Machine, delete_volumes: bool = True
    ) -> None:
        """
        Delete a machine from the data plane.

        :param machine: The machine to delete
        """
        # Idempotent: a retry after a previous delete already destroyed/
        # undefined the domain but failed later (e.g. during volume
        # cleanup below) must not crash here just because the domain is
        # already gone.
        try:
            domain = self._client.lookupByUUIDString(str(machine.uuid))
        except libvirt.libvirtError as e:
            if e.get_error_code() != libvirt.VIR_ERR_NO_DOMAIN:
                raise
            domain = None

        # Volume-to-machine attribution is derived from the domain's own
        # XML (disk attachments), so the volumes must be listed while the
        # domain is still defined - once undefined below, `list_volumes`
        # can no longer find them and cleanup would silently skip them.
        volumes = self.list_volumes(machine) if delete_volumes else ()

        if domain is not None:
            # Remove the libvirt domain
            try:
                domain.destroy()
            except libvirt.libvirtError:
                LOG.debug("The domain is not in the running state")
            domain.undefine()

        for volume in volumes:
            self.delete_volume(volume)

        LOG.debug("The domain %s has been destroyed", machine.uuid)

    def get_machine(
        self, machine: sys_uuid.UUID
    ) -> tp.Tuple[pool_base.Machine, tp.Tuple[pool_base.Port, ...]]:
        """Get machine from data plane."""
        domain = self._client.lookupByUUIDString(str(machine))
        return self._domain2machine(domain)

    @dry_run_decorator()
    def set_machine_cores(self, machine: pool_base.Machine, cores: int) -> None:
        """Set machine cores."""
        ports = self._list_interfaces(machine)
        volumes = self.list_volumes(machine)

        # TODO(akremenetsky): It's only for backward compatibility
        # This part has to be removed once all machines are migrated.
        # Or this part can be reworked to convert legacy to new format.
        domain = self._client.lookupByUUIDString(str(machine.uuid))
        legacy_domain = self._is_legacy_domain(ET.fromstring(domain.XMLDesc()))

        self.delete_machine(machine, delete_volumes=False)

        machine.cores = cores
        self.create_machine(
            machine,
            volumes=volumes,
            ports=ports,
            legacy_machine=legacy_domain,
        )
        LOG.debug("The domain %s was updated with cores %s", machine.uuid, cores)

    @dry_run_decorator()
    def set_machine_ram(self, machine: pool_base.Machine, ram: int) -> None:
        """Set machine ram."""
        ports = self._list_interfaces(machine)
        volumes = self.list_volumes(machine)

        # TODO(akremenetsky): It's only for backward compatibility
        # This part has to be removed once all machines are migrated.
        # Or this part can be reworked to convert legacy to new format.
        domain = self._client.lookupByUUIDString(str(machine.uuid))
        legacy_domain = self._is_legacy_domain(ET.fromstring(domain.XMLDesc()))

        self.delete_machine(machine, delete_volumes=False)

        machine.ram = ram
        self.create_machine(
            machine,
            volumes=volumes,
            ports=ports,
            legacy_machine=legacy_domain,
        )
        LOG.debug("The domain %s was updated with ram %s", machine.uuid, ram)

    @dry_run_decorator()
    def reset_machine(self, machine: pool_base.Machine) -> None:
        """Reset the machine."""
        domain = self._client.lookupByUUIDString(str(machine.uuid))

        try:
            domain.destroy()
        except libvirt.libvirtError:
            LOG.debug("The domain is not in the running state")

        domain.create()
        LOG.debug("The domain %s was reset", str(machine.uuid))

    @dry_run_decorator()
    def shutdown_machine(self, machine: pool_base.Machine, force: bool = False) -> None:
        """Shutdown the machine."""
        domain = self._client.lookupByUUIDString(str(machine.uuid))
        if not domain.isActive():
            LOG.debug("The domain %s is already shut off", machine.uuid)
            return

        if force:
            domain.destroy()
        else:
            domain.shutdown()
        LOG.debug("The domain %s was shutdown(forced=%s)", machine.uuid, force)

    @dry_run_decorator()
    def start_machine(self, machine: pool_base.Machine) -> None:
        """Start the machine."""
        domain = self._client.lookupByUUIDString(str(machine.uuid))

        # Paused and suspended domains are active, so wake them up
        # instead of starting. A domain paused on an I/O error is paused
        # again until the error is fixed.
        state, _ = domain.state()
        if state == libvirt.VIR_DOMAIN_PAUSED:
            domain.resume()
            LOG.debug("The domain %s was resumed", machine.uuid)
            return

        if state == libvirt.VIR_DOMAIN_PMSUSPENDED:
            domain.pMWakeup()
            LOG.debug("The domain %s was woken up", machine.uuid)
            return

        if domain.isActive():
            LOG.debug("The domain %s is already running", machine.uuid)
            return

        domain.create()
        LOG.debug("The domain %s was started", machine.uuid)

    @dry_run_decorator()
    def rename_machine(self, machine: pool_base.Machine, name: str) -> None:
        """Rename the machine."""
        origin_name = machine.name
        try:
            ports = self._list_interfaces(machine)
            volumes = self.list_volumes(machine)

            # TODO(akremenetsky): It's only for backward compatibility
            # This part has to be removed once all machines are migrated.
            # Or this part can be reworked to convert legacy to new format.
            domain = self._client.lookupByUUIDString(str(machine.uuid))
            legacy_domain = self._is_legacy_domain(ET.fromstring(domain.XMLDesc()))

            self.delete_machine(machine, delete_volumes=False)
            machine.name = name
            self.create_machine(
                machine,
                volumes=volumes,
                ports=ports,
                legacy_machine=legacy_domain,
            )
        except:
            machine.name = origin_name
            raise
        LOG.debug("The domain %s was renamed to %s", origin_name, name)

    @dry_run_decorator()
    def recreate_machine(
        self,
        machine: pool_base.Machine,
        ports: tp.Optional[tp.Collection[pool_base.Port]] = None,
    ) -> None:
        """Recreate the machine."""
        if ports is None:
            ports = self._list_interfaces(machine)

        volumes = self.list_volumes(machine)

        # TODO(akremenetsky): It's only for backward compatibility
        # This part has to be removed once all machines are migrated.
        # Or this part can be reworked to convert legacy to new format.
        domain = self._client.lookupByUUIDString(str(machine.uuid))
        legacy_domain = self._is_legacy_domain(ET.fromstring(domain.XMLDesc()))

        self.delete_machine(machine, delete_volumes=False)
        self.create_machine(
            machine,
            volumes=volumes,
            ports=ports,
            legacy_machine=legacy_domain,
        )
        LOG.debug("The domain %s was recreated", machine.uuid)

    def list_storage_pools(self) -> tp.List[pool_base.ThinStoragePool]:
        """List storage pools."""
        pools = []
        _pools = self._client.listAllStoragePools()

        # TODO(akremenetsky): Need to update information about volumes
        for p in _pools:
            pool_element = ET.fromstring(p.XMLDesc())
            pool_type = pool_element.get("type")

            pools.append(
                pool_base.ThinStoragePool(
                    uuid=sys_uuid.UUID(p.UUIDString()),
                    name=p.name(),
                    capacity_usable=p.info()[1] >> 30,  # GB
                    available_actual=p.info()[3] >> 30,  # GB
                    pool_type=pool_type,
                )
            )

        return pools
