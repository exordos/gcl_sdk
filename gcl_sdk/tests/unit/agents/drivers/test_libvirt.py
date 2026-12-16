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

from unittest import mock
import uuid as sys_uuid
from xml.dom import minidom
from xml.etree import ElementTree as ET

import pytest

# The libvirt driver imports the `libvirt` python bindings at module level.
# They ship as the optional `gcl_sdk[libvirt]` extra, so skip this module
# instead of failing collection when it's not installed.
pytest.importorskip("libvirt")

import libvirt

from gcl_sdk.agents.universal.drivers import libvirt as libvirt_driver
from gcl_sdk.agents.universal.drivers import pool as pool_base
from gcl_sdk.infra import constants as ic


def _local_driver() -> libvirt_driver.LibvirtPoolDriver:
    # libvirt's built-in "test" driver simulates a hypervisor in-memory -
    # no real virtualization or daemon needed, so real libvirt calls
    # (lookupByUUIDString, etc.) can be exercised end-to-end.
    spec = pool_base.LibvirtPoolDriverSpec(
        connection_uri="test:///default", storage_pool="default-pool"
    )
    pool = pool_base.MachinePool(
        uuid=sys_uuid.uuid4(), name="test-pool", driver_spec=spec
    )
    return libvirt_driver.LibvirtPoolDriver(pool)


def _multi_pool_driver(storage_pool) -> libvirt_driver.LibvirtPoolDriver:
    spec = pool_base.ExordosLocalHyperDriverSpec(
        connection_uri="test:///default",
        node=sys_uuid.uuid4(),
        storage_pool=storage_pool,
    )
    pool = pool_base.MachinePool(
        uuid=sys_uuid.uuid4(), name="test-pool", driver_spec=spec
    )
    return libvirt_driver.LibvirtPoolDriver(pool)


class TestStoragePoolConfiguration:
    def test_plain_libvirt_spec_keeps_a_single_named_pool(self):
        driver = _local_driver()
        assert driver._storage_pool_names() == ["default-pool"]
        assert driver._storage_pool_attributes("default-pool") == ("WARM", True)

    def test_new_list_format_keeps_per_pool_attributes(self):
        driver = _multi_pool_driver(
            [
                {
                    "name": "hot-pool",
                    "tier": ic.DiskTier.HOT.value,
                    "ephemeral": True,
                },
                {"name": "cold-pool"},
            ]
        )

        assert driver._storage_pool_names() == ["hot-pool", "cold-pool"]
        assert driver._storage_pool_attributes("hot-pool") == (
            ic.DiskTier.HOT.value,
            True,
        )
        # Attributes omitted from an entry fall back to the same defaults
        # as a single libvirt pool.
        assert driver._storage_pool_attributes("cold-pool") == (
            ic.DiskTier.WARM.value,
            True,
        )

        volume = pool_base.MachineVolume(
            uuid=sys_uuid.uuid4(),
            name="vol",
            size=1,
            project_id=sys_uuid.uuid4(),
            storage_pool="hot-pool",
        )
        assert driver._storage_pool_name_for(volume) == "hot-pool"


def _define_second_pool(driver: libvirt_driver.LibvirtPoolDriver) -> None:
    # libvirt's "test" driver keeps its state for the life of the process,
    # not per connection - a pool defined by an earlier test is still
    # there, so this must be idempotent.
    try:
        vir_pool = driver._client.storagePoolLookupByName("second-pool")
    except libvirt.libvirtError:
        xml = """
        <pool type='dir'>
          <name>second-pool</name>
          <target>
            <path>/second-pool</path>
          </target>
        </pool>
        """
        vir_pool = driver._client.storagePoolDefineXML(xml)

    if not vir_pool.isActive():
        vir_pool.create()


class TestGetVolumeStoragePool:
    """Regression: a volume discovered in a non-default pool (via
    `list_volumes`/`get_volume`) used to come back with `storage_pool`
    left as None, so a later attach/detach/resize on it would raise
    ValueError in a multi-pool configuration (`_storage_pool_name_for`
    can't guess which of several pools it belongs to). Both `list_volumes`
    and `get_volume` must stamp the pool it was actually found in.
    """

    def _driver_with_second_pool(self) -> libvirt_driver.LibvirtPoolDriver:
        driver = _multi_pool_driver([{"name": "default-pool"}, {"name": "second-pool"}])
        _define_second_pool(driver)
        return driver

    def test_get_volume_reports_the_pool_it_was_found_in(self):
        driver = self._driver_with_second_pool()
        volume_uuid = sys_uuid.uuid4()
        created = driver.create_volume(
            pool_base.MachineVolume(
                uuid=volume_uuid,
                name=str(volume_uuid),
                size=1,
                project_id=sys_uuid.uuid4(),
                storage_pool="second-pool",
            )
        )
        assert created.storage_pool == "second-pool"

        fetched = driver.get_volume(volume_uuid)

        assert fetched.storage_pool == "second-pool"
        # Would raise ValueError before the fix: with storage_pool unset
        # and two pools configured, there's no way to tell which one.
        assert driver._storage_pool_name_for(fetched) == "second-pool"

    def test_list_volumes_reports_the_pool_each_volume_was_found_in(self):
        driver = self._driver_with_second_pool()
        volume_uuid = sys_uuid.uuid4()
        driver.create_volume(
            pool_base.MachineVolume(
                uuid=volume_uuid,
                name=str(volume_uuid),
                size=1,
                project_id=sys_uuid.uuid4(),
                storage_pool="second-pool",
            )
        )

        listed = {v.uuid: v for v in driver.list_volumes()}

        assert listed[volume_uuid].storage_pool == "second-pool"


class TestDeleteMachine:
    def test_is_idempotent_when_the_domain_is_already_gone(self):
        driver = _local_driver()
        machine = pool_base.Machine(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            name="never-existed",
            cores=1,
            ram=512,
        )

        # Must not raise, even though no such domain was ever defined.
        driver.delete_machine(machine, delete_volumes=False)

    def test_volume_cleanup_still_runs_when_the_domain_is_already_gone(self):
        driver = _local_driver()
        machine = pool_base.Machine(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            name="never-existed",
            cores=1,
            ram=512,
        )

        # The missing-domain path must fall through to volume cleanup,
        # not skip it.
        with mock.patch.object(
            driver, "list_volumes", return_value=[]
        ) as mock_list_volumes:
            driver.delete_machine(machine, delete_volumes=True)

        mock_list_volumes.assert_called_once_with(machine)

    def test_removes_the_machines_volume(self):
        # Regression: volume-to-machine attribution is read from the
        # domain's own XML, so the volume must be looked up before the
        # domain is undefined - otherwise cleanup silently finds nothing
        # and the volume (and its disk) is orphaned forever.
        spec = pool_base.LibvirtPoolDriverSpec(
            connection_uri="test:///default", storage_pool="default-pool"
        )
        pool = pool_base.MachinePool(
            uuid=sys_uuid.uuid4(), name="test-pool", driver_spec=spec
        )
        driver = libvirt_driver.LibvirtPoolDriver(pool)
        machine = pool_base.Machine(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            name="vm1",
            cores=1,
            ram=512,
        )
        volume_uuid = sys_uuid.uuid4()
        volume = pool_base.MachineVolume(
            uuid=volume_uuid,
            project_id=sys_uuid.uuid4(),
            size=1,
            index=0,
            machine=machine.uuid,
            name=str(volume_uuid),
        )
        volume = driver.create_volume(volume)
        port = pool_base.Port(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            mac="52:54:00:11:22:33",
            source="default",
            status="ACTIVE",
        )
        driver.create_machine(machine, [volume], [port])

        storage_pool = driver._client.storagePoolLookupByName("default-pool")
        previous = {v.name() for v in storage_pool.listAllVolumes()}
        volume_name = driver._vir_volume_name(storage_pool, volume)
        assert volume_name in previous
        driver.delete_machine(machine, delete_volumes=True)
        assert {v.name() for v in storage_pool.listAllVolumes()} == previous - {
            volume_name
        }


class TestRemoveDirectChildren:
    def test_removes_only_direct_children_leaving_nested_matches_alone(self):
        # getElementsByTagName searches the whole subtree recursively -
        # a naive removeChild(node) on a match found deeper in the tree
        # (not a direct child of root) raises NotFoundErr.
        doc = minidom.parseString("<root><a>direct</a><b><a>nested</a></b></root>")
        root = doc.firstChild

        libvirt_driver.XMLLibvirtInstance._remove_direct_children(root, "a")

        assert root.getElementsByTagName("a") == doc.getElementsByTagName("b")[
            0
        ].getElementsByTagName("a")
        assert len(doc.getElementsByTagName("a")) == 1
        assert doc.getElementsByTagName("a")[0].firstChild.data == "nested"

    def test_leaves_other_tag_names_alone(self):
        doc = minidom.parseString("<root><a>1</a><c>2</c></root>")
        root = doc.firstChild

        libvirt_driver.XMLLibvirtInstance._remove_direct_children(root, "a")

        assert len(doc.getElementsByTagName("a")) == 0
        assert len(doc.getElementsByTagName("c")) == 1

    def test_re_setting_a_tag_with_a_same_named_nested_element_does_not_crash(self):
        # Regression: domain_set_vcpu/domain_set_memory/etc. re-set their
        # tag on every call - this must not crash even if some unrelated
        # nested element happens to share the tag name.
        domain = libvirt_driver.XMLLibvirtInstance(libvirt_driver.domain_template)
        devices = ET.fromstring(domain.xml).find("devices")
        assert devices is not None  # sanity: domain_template has one

        domain.set_vcpu(2)
        domain.set_vcpu(4)
        domain.set_memory(1024)
        domain.set_memory(2048)

        element = ET.fromstring(domain.xml)
        assert element.find(".//vcpu").text == "4"
        assert element.find(".//currentMemory").text == "2048"


@pytest.mark.parametrize(
    "image_path, disk_type, source_attribute, driver_attributes",
    [
        (
            "/dev/zvol/pool/disk",
            "block",
            "dev",
            {
                "name": "qemu",
                "type": "raw",
                "discard": "unmap",
                "cache": "none",
                "error_policy": "enospace",
            },
        ),
        (
            "/var/lib/libvirt/images/disk.qcow2",
            "file",
            "file",
            {"name": "qemu", "type": "qcow2", "discard": "unmap"},
        ),
    ],
)
def test_disk_device_xml(image_path, disk_type, source_attribute, driver_attributes):
    disk = ET.fromstring(libvirt_driver.XMLLibvirtInstance.disk_device_xml(image_path))

    assert disk.get("type") == disk_type
    assert disk.find("source").get(source_attribute) == image_path
    assert disk.find("driver").attrib == driver_attributes


class TestVhostuserDisk:
    def test_disk_xml_shape(self):
        # Shape validated against libvirt's RelaxNG schema
        # (diskSourceVhostUser in domaincommon.rng): type='unix' source
        # with no `mode` attribute (that only applies to network
        # interfaces, not disk sources) plus an optional <reconnect>.
        xml = libvirt_driver.XMLLibvirtInstance.vhostuser_disk_xml(
            "/run/rawstor/00000000-0000-0000-0000-000000000001.sock",
            device="vdb",
        )
        disk = ET.fromstring(xml)

        assert disk.get("type") == "vhostuser"
        assert disk.find("driver").get("queues") == "4"
        assert disk.find("driver").get("queue_size") == "128"
        assert disk.get("device") == "disk"
        assert disk.find("driver").get("name") == "qemu"

        source = disk.find("source")
        assert source.get("type") == "unix"
        assert (
            source.get("path")
            == "/run/rawstor/00000000-0000-0000-0000-000000000001.sock"
        )
        assert source.get("mode") is None

        reconnect = source.find("reconnect")
        assert reconnect.get("enabled") == "yes"

        target = disk.find("target")
        assert target.get("dev") == "vdb"
        assert target.get("bus") == "virtio"

    def test_domain_add_vhostuser_disk_appends_to_devices(self):
        domain = libvirt_driver.XMLLibvirtInstance(libvirt_driver.domain_template)

        domain.add_vhostuser_disk(
            "/run/rawstor/00000000-0000-0000-0000-000000000002.sock", device="vdc"
        )

        disks = ET.fromstring(domain.xml).findall(".//devices/disk")
        assert len(disks) == 1
        assert disks[0].get("type") == "vhostuser"
        assert disks[0].find("target").get("dev") == "vdc"

    def test_set_shared_memory_adds_memory_backing(self):
        # Regression: libvirt refuses to attach a vhostuser disk
        # ("'vhostuser' requires shared memory") unless the domain was
        # defined with this element - it can't be added after the fact.
        domain = libvirt_driver.XMLLibvirtInstance(libvirt_driver.domain_template)

        domain.set_shared_memory()

        memory_backing = ET.fromstring(domain.xml).find("memoryBacking")
        assert memory_backing is not None
        assert memory_backing.find("access").get("mode") == "shared"
        # Regression: without an explicit memfd source, libvirt backs the
        # shared region with a plain file under its own memory_backing_dir
        # (ordinary disk unless the host happens to point that at tmpfs) -
        # guest RAM would then be reclaimable/writeback-able like any
        # other file-backed page, even with no swap configured.
        assert memory_backing.find("source").get("type") == "memfd"

    def test_set_shared_memory_is_idempotent(self):
        domain = libvirt_driver.XMLLibvirtInstance(libvirt_driver.domain_template)

        domain.set_shared_memory()
        domain.set_shared_memory()

        memory_backings = ET.fromstring(domain.xml).findall("memoryBacking")
        assert len(memory_backings) == 1


class TestVolumeAttachments:
    def test_skips_vhostuser_disks_without_warning(self, caplog):
        # Regression: a vhostuser disk's <source> carries its path in a
        # `path` attribute (type="unix"), not `file`/`dev` -- this used to
        # be treated as a genuine "couldn't find this disk's path" failure
        # and logged a warning every reconciliation pass, even though a
        # vhostuser disk (rawstor's own) was never going to be one of
        # this storage pool's volumes in the first place.
        driver = _local_driver()

        root = ET.fromstring(
            """
            <domain>
              <devices>
                <disk type="vhostuser" device="disk">
                  <source type="unix"
                          path="/run/rawstor/00000000-0000-0000-0000-000000000001.sock" />
                  <target dev="vda" bus="virtio" />
                </disk>
                <disk type="file" device="disk">
                  <source file="/var/lib/libvirt/images/pool-volume.qcow2" />
                  <target dev="vdb" bus="virtio" />
                </disk>
              </devices>
            </domain>
            """
        )
        volume = mock.Mock()
        volume.path.return_value = "/var/lib/libvirt/images/pool-volume.qcow2"

        with caplog.at_level("WARNING"):
            attachments = driver._volume_attachments(
                domains=[("fake-domain", root)], volumes=[volume]
            )

        assert "Unable to detect" not in caplog.text
        # The pool volume is still matched correctly, at index 1: the
        # vhostuser disk ahead of it in the XML isn't a match (it was
        # never going to be one of this storage pool's own volumes), but
        # it still occupies a device letter (vda), so it still counts
        # toward this disk's position.
        assert attachments[volume] == ("fake-domain", 1)


def test_domain_console_logs_to_file():
    log_path = "/var/log/libvirt/qemu/test-vm.console.log"

    domain = libvirt_driver.XMLLibvirtInstance(libvirt_driver.domain_template)
    domain.set_console_log(log_path)

    console = ET.fromstring(domain.xml).find(".//devices/console")
    assert console is not None

    log = console.find("log")
    assert log is not None

    assert console.get("type") == "pty"
    assert log.get("file") == log_path
    assert log.get("append") == "on"


def test_recreate_preserves_global_disk_order_across_pools():
    driver = _multi_pool_driver([{"name": "default-pool"}, {"name": "second-pool"}])
    _define_second_pool(driver)
    machine = pool_base.Machine(
        uuid=sys_uuid.uuid4(),
        project_id=sys_uuid.uuid4(),
        name="multi-pool-order",
        cores=1,
        ram=512,
    )
    root_uuid, data_uuid = sys_uuid.uuid4(), sys_uuid.uuid4()
    root = driver.create_volume(
        pool_base.MachineVolume(
            uuid=root_uuid,
            name=str(root_uuid),
            project_id=machine.project_id,
            size=1,
            storage_pool="second-pool",
            index=0,
        )
    )
    data = driver.create_volume(
        pool_base.MachineVolume(
            uuid=data_uuid,
            name=str(data_uuid),
            project_id=machine.project_id,
            size=1,
            storage_pool="default-pool",
            index=1,
        )
    )
    port = pool_base.Port(
        uuid=sys_uuid.uuid4(),
        project_id=machine.project_id,
        mac="52:54:00:11:22:44",
        source="default",
        status="ACTIVE",
    )
    driver.create_machine(machine, [root, data], [port])

    def disk_paths():
        xml = ET.fromstring(
            driver._client.lookupByUUIDString(str(machine.uuid)).XMLDesc()
        )
        return [
            (disk.find("target").get("dev"), disk.find("source").get("file"))
            for disk in xml.findall("./devices/disk")
            if disk.get("device") == "disk"
        ]

    try:
        before = disk_paths()
        listed = list(driver.list_volumes(machine))
        assert [(volume.uuid, volume.index) for volume in listed] == [
            (root.uuid, 0),
            (data.uuid, 1),
        ]
        driver.recreate_machine(machine, ports=[port])
        assert disk_paths() == before
    finally:
        driver.delete_machine(machine, delete_volumes=True)


class TestPowerState:
    @pytest.mark.parametrize(
        ("state", "expected"),
        [
            (libvirt_driver.libvirt.VIR_DOMAIN_RUNNING, pool_base.PowerState.ON),
            (libvirt_driver.libvirt.VIR_DOMAIN_BLOCKED, pool_base.PowerState.ON),
            (libvirt_driver.libvirt.VIR_DOMAIN_SHUTOFF, pool_base.PowerState.OFF),
            (libvirt_driver.libvirt.VIR_DOMAIN_SHUTDOWN, pool_base.PowerState.UNKNOWN),
            (libvirt_driver.libvirt.VIR_DOMAIN_PAUSED, pool_base.PowerState.UNKNOWN),
            (libvirt_driver.libvirt.VIR_DOMAIN_CRASHED, pool_base.PowerState.UNKNOWN),
        ],
    )
    def test_domain_state_to_power_state(self, state, expected):
        domain = mock.Mock()
        domain.state.return_value = (state, 0)

        assert libvirt_driver.LibvirtPoolDriver._domain_power_state(domain) == (
            expected
        )

    def test_shutdown_and_start_are_idempotent(self):
        driver = _local_driver()
        # The built-in domain of the libvirt "test" driver, it's running
        domain = driver._client.lookupByName("test")
        machine = pool_base.Machine(
            uuid=sys_uuid.UUID(domain.UUIDString()),
            project_id=sys_uuid.uuid4(),
            name="test",
            cores=1,
            ram=512,
        )

        driver.shutdown_machine(machine, force=True)
        driver.shutdown_machine(machine, force=True)
        assert not domain.isActive()

        driver.start_machine(machine)
        driver.start_machine(machine)
        assert domain.isActive()

    def test_start_resumes_paused_domain(self):
        driver = _local_driver()
        # The built-in domain of the libvirt "test" driver, it's running
        domain = driver._client.lookupByName("test")
        machine = pool_base.Machine(
            uuid=sys_uuid.UUID(domain.UUIDString()),
            project_id=sys_uuid.uuid4(),
            name="test",
            cores=1,
            ram=512,
        )
        domain.suspend()

        driver.start_machine(machine)

        assert domain.state()[0] == libvirt_driver.libvirt.VIR_DOMAIN_RUNNING

    def test_start_wakes_up_suspended_domain(self):
        # The "test" driver doesn't support PM suspend
        driver = _local_driver()
        driver._client_instance = mock.Mock()
        domain = driver._client.lookupByUUIDString.return_value
        domain.state.return_value = (
            libvirt_driver.libvirt.VIR_DOMAIN_PMSUSPENDED,
            0,
        )
        machine = mock.Mock(uuid=sys_uuid.uuid4())

        driver.start_machine(machine)

        domain.pMWakeup.assert_called_once()
        domain.create.assert_not_called()


def test_interface_xml_ovs_virtualport_carries_iface_id():
    xml = libvirt_driver.XMLLibvirtInstance.interface_xml(
        iface_type="bridge",
        source="br-int",
        mac="52:54:00:aa:bb:cc",
        interface_id="11111111-2222-3333-4444-555555555555",
    )
    iface = ET.fromstring(xml)
    assert iface.find("source").get("bridge") == "br-int"
    vport = iface.find("virtualport")
    assert vport is not None and vport.get("type") == "openvswitch"
    params = vport.find("parameters")
    assert params.get("interfaceid") == "11111111-2222-3333-4444-555555555555"


def test_an_overlay_port_is_plugged_parked_not_as_a_trunk():
    """Untagged, an OVS port is a trunk: from the moment libvirt plugs the
    tap until the evpn agent tags it, the guest could send into and hear
    every tenant's VLAN on br-int. It waits on a VLAN the agent never
    hands out."""
    xml = libvirt_driver.XMLLibvirtInstance.interface_xml(
        iface_type="bridge",
        source="br-int",
        mac="52:54:00:aa:bb:cc",
        interface_id="11111111-2222-3333-4444-555555555555",
    )
    tags = ET.fromstring(xml).findall("vlan/tag")
    assert [t.get("id") for t in tags] == ["4095"]
    assert libvirt_driver.OVS_PARKING_VLAN not in range(1, 4095)


def test_interface_xml_without_id_has_no_virtualport():
    xml = libvirt_driver.XMLLibvirtInstance.interface_xml(
        iface_type="bridge", source="br0", mac="52:54:00:aa:bb:cc"
    )
    assert ET.fromstring(xml).find("virtualport") is None
    assert ET.fromstring(xml).find("vlan") is None


def _driver_with(spec_kwargs, existing_networks=()):
    drv = object.__new__(libvirt_driver.LibvirtPoolDriver)
    drv._spec = pool_base.LibvirtPoolDriverSpec(
        network="exordos-core-net",
        storage_pool="default",
        connection_uri="qemu:///system",
        **spec_kwargs,
    )

    client = mock.MagicMock()

    def lookup(name):
        if name in existing_networks:
            return mock.MagicMock()
        raise libvirt_driver.libvirt.libvirtError("no network")

    client.networkLookupByName.side_effect = lookup
    drv._client_instance = client
    client.isAlive.return_value = 1
    return drv


def _port(source, overlay=False):
    port = pool_base.Port(
        project_id=sys_uuid.UUID("12345678-c625-4fee-81d5-f691897b8142"),
        source=source,
        mac=pool_base.Port.generate_mac(),
    )
    port.overlay = overlay
    return port


def test_iface_args_overlay_port_goes_to_br_int():
    """A port of an overlay network: bridge br-int + openvswitch
    virtualport (iface-id)."""

    drv = _driver_with({"ovs": True})
    port = _port("private", overlay=True)
    args = drv._iface_args(port)
    assert args["iface_type"] == "bridge"
    assert args["source"] == "br-int"
    assert args["interface_id"] == str(port.uuid)


def test_iface_args_boot_port_keeps_network_path():
    """A boot/flat port must NOT get a virtualport even on an ovs pool —
    it would break the netboot NIC."""

    drv = _driver_with({"ovs": True})
    port = _port("exordos-core-boot-net")
    args = drv._iface_args(port)
    assert args["iface_type"] == "network"
    assert args["source"] == "exordos-core-boot-net"
    assert args["interface_id"] is None


def test_iface_args_flat_subnet_without_libvirt_network_is_not_overlay():
    """The regression that replaced a guess with an answer.

    A subnet of a flat network that no libvirt network is named after used
    to be mistaken for an overlay port and plugged into br-int, where
    nothing is wired — silently, the guest simply unreachable. It has to
    take the classic path, so libvirt refuses the unknown network aloud.
    """

    drv = _driver_with({"ovs": True})
    port = _port("fip-pool")
    args = drv._iface_args(port)
    assert args["iface_type"] == "network"
    assert args["source"] == "fip-pool"
    assert args["interface_id"] is None


def test_iface_args_non_ovs_pool_unchanged():
    drv = _driver_with({})
    port = _port("private", overlay=True)
    args = drv._iface_args(port)
    assert args["iface_type"] == "network"
    assert args["interface_id"] is None


def test_a_classic_port_without_a_source_takes_the_fallback():
    drv = _driver_with({})
    port = _port(None)

    assert drv._iface_args(port)["source"] is None
    assert drv._iface_args(port, fallback_source="br-hot")["source"] == "br-hot"


def test_attaching_a_port_without_a_source_uses_the_pools_iface_source():
    drv = _driver_with({"iface_source": "br-hot"})
    domain = drv._client_instance.lookupByUUIDString.return_value
    machine = mock.MagicMock(uuid=sys_uuid.uuid4())

    drv.attach_port(machine, _port(None))

    iface = ET.fromstring(domain.attachDeviceFlags.call_args.args[0])
    assert iface.find("source").get("network") == "br-hot"


def _rendered_iface(drv, port, rom_on_host):
    with mock.patch.object(libvirt_driver.os.path, "exists", return_value=rom_on_host):
        args = drv._iface_args(port)
    return ET.fromstring(libvirt_driver.XMLLibvirtInstance.interface_xml(**args))


def test_a_flat_guest_of_an_sdn_pool_boots_from_the_pools_rom():
    """The iPXE ROM is an overlay guest's; a flat guest of the same pool
    renders what it did before the pool served an overlay."""
    port = _port("exordos-core-net")
    for spec in ({"ovs": True}, {}):
        assert _rendered_iface(_driver_with(spec), port, True).find("rom") is None

    drv = _driver_with({"ovs": True, "iface_rom_file": "/pool.rom"})
    rom = _rendered_iface(drv, port, True).find("rom")
    assert rom.get("file") == "/pool.rom"


def test_an_overlay_guest_boots_from_the_ipxe_rom_the_host_has():
    drv = _driver_with({"ovs": True, "iface_rom_file": "/pool.rom"})
    port = _port("private", overlay=True)

    rom = _rendered_iface(drv, port, True).find("rom")
    assert rom.get("file") == libvirt_driver.OVERLAY_IPXE_ROM
    assert _rendered_iface(drv, port, False).find("rom").get("file") == "/pool.rom"


def test_a_port_without_the_overlay_answer_takes_the_classic_path():
    """The agent rebuilds a port from a few fields and a placeholder
    subnet, so the answer has to travel with it. Absent, the classic
    path is the safe reading."""
    drv = _driver_with({"ovs": True})

    bare = pool_base.Port(
        project_id=sys_uuid.UUID("12345678-c625-4fee-81d5-f691897b8142"),
        source="private",
        mac=pool_base.Port.generate_mac(),
    )
    assert drv._iface_args(bare)["interface_id"] is None


def test_interface_xml_omits_mtu_when_none():
    xml = libvirt_driver.XMLLibvirtInstance.interface_xml(
        iface_type="bridge",
        source="br-int",
        mac="52:54:00:aa:bb:cc",
        mtu=None,
        interface_id="11111111-2222-3333-4444-555555555555",
    )
    assert ET.fromstring(xml).find("mtu") is None


def test_overlay_port_omits_mtu_while_flat_keeps_pool_iface_mtu():
    drv = _driver_with({"ovs": True, "iface_mtu": 1500})
    overlay_iface = _rendered_iface(drv, _port("private", overlay=True), False)
    flat_iface = _rendered_iface(drv, _port("exordos-core-net", overlay=False), False)

    assert overlay_iface.find("mtu") is None
    assert flat_iface.find("mtu").get("size") == "1500"


def test_resize_preserves_overlay_interface_identity_and_flat_transport():
    driver = _driver_with({"ovs": True})
    overlay = _port("private", overlay=True)
    flat = _port("transport")
    interfaces = "".join(
        libvirt_driver.XMLLibvirtInstance.interface_xml(
            mac=p.mac, **driver._iface_args(p)
        )
        for p in (overlay, flat)
    )
    domain = driver._client_instance.lookupByUUIDString.return_value
    domain.XMLDesc.return_value = (
        "<domain><devices>" + interfaces + "</devices></domain>"
    )
    restored = driver._list_interfaces(mock.Mock(uuid=sys_uuid.uuid4()))
    assert restored[0].uuid == overlay.uuid
    assert restored[0].overlay is True
    assert driver._iface_args(restored[0])["interface_id"] == str(overlay.uuid)
    assert driver._iface_args(restored[0])["source"] == "br-int"
    assert restored[1].overlay is False
    assert driver._iface_args(restored[1])["interface_id"] is None
    assert driver._iface_args(restored[1])["source"] == "transport"
