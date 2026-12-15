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

import errno
import os
import subprocess
import types
from unittest import mock
import uuid as sys_uuid
from xml.etree import ElementTree as ET

import pytest

# The driver imports `libvirt` and `rawstor` python bindings at module
# level. They ship as optional extras (not installed in every dev/CI
# environment), so skip this module instead of failing collection.
pytest.importorskip("libvirt")
pytest.importorskip("rawstor").initialize(insecure=True)

from gcl_sdk.agents.universal.drivers import exordos_hyper  # noqa: E402
from gcl_sdk.agents.universal.drivers import libvirt as libvirt_driver  # noqa: E402
from gcl_sdk.agents.universal.drivers import pool as pool_base  # noqa: E402


def _driver(
    tmp_path, node=None, storage_pool=None
) -> exordos_hyper.ExordosLocalHyperDriver:
    # libvirt's built-in "test" driver simulates a hypervisor in-memory -
    # no real virtualization or daemon needed. This hypervisor has no
    # rawstor backing store of its own - a rawstor-backed volume is only
    # ever one scheduled onto a remote StorageCluster, addressed via
    # `volume.storage_location` (see _rawstor_location below).
    spec = pool_base.ExordosLocalHyperDriverSpec(
        connection_uri="test:///default",
        node=node or sys_uuid.uuid4(),
        storage_pool=[{"name": storage_pool}]
        if isinstance(storage_pool, str)
        else (storage_pool or []),
    )
    pool = pool_base.MachinePool(
        uuid=sys_uuid.uuid4(), name="rawstor-pool", driver_spec=spec
    )
    driver = exordos_hyper.ExordosLocalHyperDriver(pool)
    driver._vhost_drop_in_dir = lambda identifier: str(
        tmp_path / "drop-ins" / f"rawstor-vhost@{identifier}.service.d"
    )
    return driver


@pytest.fixture
def file_objects(monkeypatch):
    """Represent objects already provisioned by the Core agent."""
    targets = {}
    original = exordos_hyper.rawstor.Target
    monkeypatch.setattr(
        exordos_hyper.rawstor,
        "Target",
        lambda uri: targets[uri] if uri in targets else original(uri),
    )

    def provision(driver, volume):
        uri = driver._target_uri(volume.uuid, driver._rawstor_address(volume))
        target = mock.MagicMock(uri=uri, account=str(volume.project_id))
        target.spec.return_value = types.SimpleNamespace(
            size=volume.size << 30, chunk_size=1 << 30
        )
        target.meta.return_value = [
            types.SimpleNamespace(account=str(volume.project_id))
        ]
        targets[uri] = target
        return target

    return provision


def _rawstor_location(tmp_path) -> str:
    # A real, local, daemon-less rawstor backend (see pyrawstor/tests) -
    # stands in for the address a remote StorageCluster would carry.
    return f"file://{tmp_path}"


def _redirect_vhost_drop_in(monkeypatch, driver, tmp_path):
    """Keep the vhost drop-in file under tmp_path, not /etc/systemd/system."""
    drop_in_root = tmp_path / "drop-ins"
    monkeypatch.setattr(
        driver,
        "_vhost_drop_in_dir",
        lambda volume_uuid: str(
            drop_in_root
            / f"{exordos_hyper.VHOST_UNIT_TEMPLATE.format(volume_uuid)}.service.d"
        ),
    )


def _no_op_systemctl(monkeypatch):
    """Record systemctl invocations instead of running the real binary."""
    calls = []

    def fake_check_call(cmd, *a, **kw):
        calls.append(cmd)
        return 0

    def fake_run(cmd, **kwargs):
        output = "loaded\n"
        if cmd[1] in ("list-units", "list-unit-files"):
            units = set()
            for call in calls:
                if call[1] == "enable":
                    units.add(call[-1])
                elif call[1] == "disable":
                    units.discard(call[-1])
            output = "".join(f"{unit}.service active\n" for unit in units)
        return subprocess.CompletedProcess(cmd, 0, stdout=output)

    monkeypatch.setattr(subprocess, "check_call", fake_check_call)
    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


class TestVolumeUuidFromSocketPath:
    def test_target_uri(self, tmp_path):
        driver = _driver(tmp_path)
        volume_uuid = sys_uuid.uuid4()
        target_uri = driver._target_uri(volume_uuid, _rawstor_location(tmp_path))
        assert driver._uuid_from_socket_path(target_uri) == volume_uuid

    def test_socket_path(self, tmp_path):
        driver = _driver(tmp_path)
        volume_uuid = sys_uuid.uuid4()
        assert driver._uuid_from_socket_path(driver._socket_path(volume_uuid)) == (
            volume_uuid
        )

    def test_garbage_returns_none(self, tmp_path):
        driver = _driver(tmp_path)
        assert driver._uuid_from_socket_path("/run/rawstor/not-a-uuid.sock") is None


class TestRawstorAttachments:
    def test_index_counts_all_disks_not_just_vhostuser_ones(self, tmp_path):
        # Regression: a machine mixing a qcow2 disk and a rawstor
        # (vhostuser) disk must report each disk's index as its position
        # among *all* disks (matching the device letter
        # _add_volumes_to_domain gave it), not its position among disks
        # of its own backend alone - the qcow2 disk here occupies vda,
        # so the vhostuser disk at vdb must be index 1, not 0.
        driver = _driver(tmp_path)
        volume_uuid = sys_uuid.uuid4()

        root = ET.fromstring(
            f"""
            <domain>
              <devices>
                <disk type="file" device="disk">
                  <source file="/var/lib/libvirt/images/other.qcow2" />
                  <target dev="vda" bus="virtio" />
                </disk>
                <disk type="vhostuser" device="disk">
                  <source type="unix"
                          path="/run/rawstor/{volume_uuid}.sock" />
                  <target dev="vdb" bus="virtio" />
                </disk>
              </devices>
            </domain>
            """
        )

        attachments = driver._rawstor_attachments([("fake-domain", root)])

        assert attachments[volume_uuid] == ("fake-domain", 1)


class TestVolumeLifecycle:
    def test_mds_volume_attaches_existing_object(self, tmp_path, monkeypatch):
        _no_op_systemctl(monkeypatch)
        driver = _driver(tmp_path)
        _redirect_vhost_drop_in(monkeypatch, driver, tmp_path)
        volume = pool_base.MachineVolume(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            size=2,
            storage_location="mds://10.20.0.2:7776/",
        )
        target = mock.MagicMock()
        target.spec.return_value = types.SimpleNamespace(size=2 << 30)
        factory = mock.MagicMock(return_value=target)
        monkeypatch.setattr(exordos_hyper.rawstor, "Target", factory)
        location_factory = mock.MagicMock()
        monkeypatch.setattr(exordos_hyper.rawstor, "Location", location_factory)
        created = driver.create_volume(volume)
        location_factory.assert_not_called()
        factory.assert_called_once_with(
            f"mds://{volume.project_id}@10.20.0.2:7776/{volume.uuid}"
        )
        target.spec.assert_called_once_with()
        target.create.assert_not_called()
        assert created.storage_location == "mds://10.20.0.2:7776/"
        assert (
            driver._read_remote_location(volume.uuid)
            == f"mds://{volume.project_id}@10.20.0.2:7776/"
        )
        with open(driver._vhost_drop_in_path(volume.uuid)) as f:
            assert (
                f'Environment=LOCATION=mds://{volume.project_id}@10.20.0.2:7776\nEnvironment="EXTRA_ARGS=--insecure"\n'
                in f.read()
            )

    def test_hypervisor_does_not_apply_storage_policy(self, tmp_path, monkeypatch):
        _no_op_systemctl(monkeypatch)
        driver = _driver(tmp_path)
        _redirect_vhost_drop_in(monkeypatch, driver, tmp_path)
        volume = pool_base.MachineVolume(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            size=2,
            storage_location="mds://10.20.0.2:7776/",
            storage_policy={
                "mirrors": 2,
                "failure_domain": "rack",
            },
        )
        target = mock.MagicMock()
        target.spec.return_value = types.SimpleNamespace(size=2 << 30)
        factory = mock.MagicMock(return_value=target)
        monkeypatch.setattr(exordos_hyper.rawstor, "Target", factory)
        location_factory = mock.MagicMock()
        monkeypatch.setattr(exordos_hyper.rawstor, "Location", location_factory)
        created = driver.create_volume(volume)
        location_factory.assert_not_called()
        factory.assert_called_once_with(
            f"mds://{volume.project_id}@10.20.0.2:7776/{volume.uuid}"
        )
        target.spec.assert_called_once_with()
        target.create.assert_not_called()
        assert created.storage_location == "mds://10.20.0.2:7776/"
        assert (
            driver._read_remote_location(volume.uuid)
            == f"mds://{volume.project_id}@10.20.0.2:7776/"
        )
        with open(driver._vhost_drop_in_path(volume.uuid)) as f:
            assert (
                f'Environment=LOCATION=mds://{volume.project_id}@10.20.0.2:7776\nEnvironment="EXTRA_ARGS=--insecure"\n'
                in f.read()
            )

    @pytest.mark.parametrize("physical_size", [None, 1 << 30, 3 << 30])
    def test_attach_rejects_missing_or_wrong_sized_object(
        self, tmp_path, monkeypatch, physical_size
    ):
        _no_op_systemctl(monkeypatch)
        driver = _driver(tmp_path)
        _redirect_vhost_drop_in(monkeypatch, driver, tmp_path)
        volume = pool_base.MachineVolume(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            size=2,
            storage_location="mds://core:7776/",
        )
        target = mock.MagicMock()
        if physical_size is None:
            target.spec.side_effect = FileNotFoundError()
        else:
            target.spec.return_value = types.SimpleNamespace(size=physical_size)
        monkeypatch.setattr(exordos_hyper.rawstor, "Target", lambda _: target)
        with pytest.raises(RuntimeError, match="Core agent"):
            driver.create_volume(volume)
        target.spec.assert_called_once_with()
        target.create.assert_not_called()
        assert driver._read_remote_location(volume.uuid) is None

    def test_create_get_list_delete(self, tmp_path, monkeypatch, file_objects):
        _no_op_systemctl(monkeypatch)
        driver = _driver(tmp_path)
        _redirect_vhost_drop_in(monkeypatch, driver, tmp_path)

        volume = pool_base.MachineVolume(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            size=1,
            storage_location=_rawstor_location(tmp_path),
        )

        target = file_objects(driver, volume)
        created = driver.create_volume(volume)
        assert created.status == pool_base.VolumeStatus.ACTIVE.value

        fetched = driver.get_volume(volume.uuid)
        assert fetched.uuid == volume.uuid
        assert fetched.size == 1
        assert fetched.machine is None
        assert fetched.project_id == volume.project_id
        target = exordos_hyper.rawstor.Target(
            driver._target_uri(volume.uuid, driver._read_remote_location(volume.uuid))
        )
        assert target.meta()[0].account == str(volume.project_id)

        # list_volumes() only enumerates rawstor volumes attached to a
        # domain on this hypervisor (it has no way to enumerate a remote
        # StorageCluster's own inventory) - a created-but-unattached
        # volume is invisible to it, unlike get_volume() by uuid above.
        assert driver.list_volumes() == []

        driver.delete_volume(created)

        with pytest.raises(pool_base.VolumeNotFoundError):
            driver.get_volume(volume.uuid)

    def test_repeated_attachment_registration_is_idempotent(
        self, tmp_path, monkeypatch, file_objects
    ):
        _no_op_systemctl(monkeypatch)
        driver = _driver(tmp_path)
        _redirect_vhost_drop_in(monkeypatch, driver, tmp_path)

        volume = pool_base.MachineVolume(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            size=1,
            storage_location=_rawstor_location(tmp_path),
        )
        target = file_objects(driver, volume)
        driver.create_volume(volume)

        driver.create_volume(volume)
        target.create.assert_not_called()

    def test_get_missing_volume_raises_not_found(self, tmp_path):
        driver = _driver(tmp_path)

        with pytest.raises(pool_base.VolumeNotFoundError):
            driver.get_volume(sys_uuid.uuid4())

    def test_delete_missing_volume_is_idempotent(self, tmp_path, monkeypatch):
        _no_op_systemctl(monkeypatch)
        driver = _driver(tmp_path)
        _redirect_vhost_drop_in(monkeypatch, driver, tmp_path)

        volume = pool_base.MachineVolume(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            size=1,
            storage_location=_rawstor_location(tmp_path),
        )

        # Must not raise, even though it was never created.
        driver.delete_volume(volume)

    def test_delete_stops_vhost_and_leaves_object_for_core(
        self, tmp_path, monkeypatch, file_objects
    ):
        # rawstor-vhost is an attachment of the volume: deleting the
        # object without stopping it first would leave a dangling
        # backend process.
        calls = _no_op_systemctl(monkeypatch)
        driver = _driver(tmp_path)
        _redirect_vhost_drop_in(monkeypatch, driver, tmp_path)

        volume = pool_base.MachineVolume(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            size=1,
            storage_location=_rawstor_location(tmp_path),
        )
        target = file_objects(driver, volume)
        driver.create_volume(volume)
        calls.clear()

        driver.delete_volume(volume)
        target.remove.assert_not_called()

        # create_volume already recorded a drop-in for this volume, so
        # its removal also triggers a daemon-reload.
        assert calls == [
            ["systemctl", "disable", "--now", f"rawstor-vhost@{volume.uuid}"],
            ["systemctl", "daemon-reload"],
        ]

    def test_delete_aborts_if_the_vhost_unit_fails_to_stop(
        self, tmp_path, monkeypatch, file_objects
    ):
        # Regression: a swallowed disable failure used to let delete_volume
        # remove the object anyway, orphaning a still-enabled unit behind
        # it - a real failure to stop must abort the delete instead.
        _no_op_systemctl(monkeypatch)
        driver = _driver(tmp_path)
        _redirect_vhost_drop_in(monkeypatch, driver, tmp_path)
        volume = pool_base.MachineVolume(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            size=1,
            storage_location=_rawstor_location(tmp_path),
        )
        target = file_objects(driver, volume)
        driver.create_volume(volume)

        def fake_check_call(cmd, *a, **kw):
            raise subprocess.CalledProcessError(1, cmd)

        monkeypatch.setattr(subprocess, "check_call", fake_check_call)

        with pytest.raises(subprocess.CalledProcessError):
            driver.delete_volume(volume)

        # The object must still exist - the delete never got past the
        # failed vhost stop.
        assert driver.get_volume(volume.uuid).uuid == volume.uuid
        target.remove.assert_not_called()

    def test_start_vhost_raises_a_clear_error_when_unit_is_missing(
        self, tmp_path, monkeypatch
    ):
        # rawstor-vhost@.service only exists if the rawstor-vhost package
        # is installed (exordos hypervisors init --with-rawstor) - a
        # hypervisor set up without that flag must fail with an
        # actionable hint, not a bare CalledProcessError.
        driver = _driver(tmp_path)

        def fake_check_call(cmd, *a, **kw):
            raise subprocess.CalledProcessError(1, cmd)

        monkeypatch.setattr(subprocess, "check_call", fake_check_call)

        with pytest.raises(RuntimeError, match="rawstor-vhost package"):
            driver._start_vhost(sys_uuid.uuid4())


class TestForeignVolumes:
    """A machine can be adopted into this pool with disks that were never
    created by this driver - e.g. the core bootstrap VM, whose qcow2
    disks are created directly by the CLI before this pool exists. The
    driver must recognize them as already satisfied rather than trying to
    create a rawstor volume and vhost-attach it on top of them.
    """

    def _foreign_machine_and_volume(self, storage_pool_name):
        # Built through the plain LibvirtPoolDriver - matches how the CLI's
        # LibvirtInfraDriver.create_stand provisions the bootstrap VM,
        # entirely independent of this pool/driver.
        #
        # The returned driver must be kept alive by the caller: libvirt's
        # "test:///default" backend only keeps its in-memory state around
        # while at least one connection to it is open - if `base_driver`
        # (and its connection) gets garbage collected, the domain/volume
        # created below disappear before a second driver can find them.
        base_spec = pool_base.LibvirtPoolDriverSpec(
            connection_uri="test:///default", storage_pool=storage_pool_name
        )
        base_pool = pool_base.MachinePool(
            uuid=sys_uuid.uuid4(), name="plain-pool", driver_spec=base_spec
        )
        base_driver = libvirt_driver.LibvirtPoolDriver(base_pool)

        machine = pool_base.Machine(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            name="vm-exordos-core-bootstrap",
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
        volume = base_driver.create_volume(volume)
        port = pool_base.Port(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            mac="52:54:00:11:22:33",
            source="default",
            status="ACTIVE",
        )
        base_driver.create_machine(machine, [volume], [port])

        return base_driver, machine, volume

    def test_get_volume_recognizes_a_foreign_qcow2_disk(self, tmp_path):
        base_driver, machine, volume = self._foreign_machine_and_volume("default-pool")
        driver = _driver(tmp_path, storage_pool="default-pool")

        found = driver.get_volume(volume.uuid)

        assert found.machine == machine.uuid
        assert found.size == volume.size
        assert base_driver is not None  # keep the connection alive until here

    def test_list_volumes_includes_a_foreign_qcow2_disk(self, tmp_path):
        base_driver, _, volume = self._foreign_machine_and_volume("default-pool")
        driver = _driver(tmp_path, storage_pool="default-pool")

        assert volume.uuid in {v.uuid for v in driver.list_volumes()}
        assert base_driver is not None  # keep the connection alive until here

    def test_attach_volume_is_a_noop_for_an_already_present_foreign_disk(
        self, tmp_path
    ):
        # Regression: attaching would build a vhostuser disk and hotplug
        # it onto a domain that already has a plain qcow2 disk in that
        # slot and no shared-memory backing - libvirt then refuses with
        # "'vhostuser' requires shared memory".
        base_driver, _, volume = self._foreign_machine_and_volume("default-pool")
        driver = _driver(tmp_path, storage_pool="default-pool")

        with pytest.raises(pool_base.VolumeAlreadyAttachedError):
            driver.attach_volume(volume)
        assert base_driver is not None  # keep the connection alive until here

    def test_without_a_storage_pool_configured_no_foreign_volumes_are_found(
        self, tmp_path
    ):
        # A hypervisor without a configured local storage_pool must not
        # crash trying to discover foreign qcow2 volumes.
        driver = _driver(tmp_path)

        assert driver.list_volumes() == []


class TestCreateMachine:
    def test_domain_is_defined_with_shared_memory(
        self, tmp_path, monkeypatch, file_objects
    ):
        # Regression: libvirt refuses to attach a vhostuser disk to a
        # domain that wasn't defined with shared memory backing, and it
        # can't be added after the fact - so every machine of this pool
        # (all of them vhost-user-backed) must get it at create time.
        _no_op_systemctl(monkeypatch)
        driver = _driver(tmp_path)
        _redirect_vhost_drop_in(monkeypatch, driver, tmp_path)
        monkeypatch.setattr(driver, "_wait_for_socket", lambda socket_path: None)

        machine = pool_base.Machine(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            name="vm1",
            cores=1,
            ram=512,
        )
        root_vol = pool_base.MachineVolume(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            size=1,
            index=0,
            machine=machine.uuid,
            storage_location=_rawstor_location(tmp_path),
        )
        file_objects(driver, root_vol)
        driver.create_volume(root_vol)

        driver.create_machine(machine, [root_vol], [])

        domain = driver._client.lookupByUUIDString(str(machine.uuid))
        memory_backing = ET.fromstring(domain.XMLDesc()).find("memoryBacking")
        assert memory_backing is not None
        assert memory_backing.find("access").get("mode") == "shared"


class TestDeleteMachine:
    def test_removes_all_volumes_and_stops_their_vhost_units(
        self, tmp_path, monkeypatch, file_objects
    ):
        # Regression: volume-to-machine attribution is read from the
        # domain's own XML, so deleting all the machine's volumes must
        # happen before the domain is undefined - otherwise the volumes
        # (and their still-running rawstor-vhost units) are silently
        # orphaned.
        calls = _no_op_systemctl(monkeypatch)
        driver = _driver(tmp_path)
        _redirect_vhost_drop_in(monkeypatch, driver, tmp_path)
        monkeypatch.setattr(driver, "_wait_for_socket", lambda socket_path: None)

        machine = pool_base.Machine(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            name="vm1",
            cores=1,
            ram=512,
        )
        root_vol = pool_base.MachineVolume(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            size=1,
            index=0,
            machine=machine.uuid,
            storage_location=_rawstor_location(tmp_path),
        )
        data_vol = pool_base.MachineVolume(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            size=2,
            index=1,
            machine=machine.uuid,
            storage_location=_rawstor_location(tmp_path),
        )
        for v in (root_vol, data_vol):
            file_objects(driver, v)
            driver.create_volume(v)

        port = pool_base.Port(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            mac="52:54:00:11:22:33",
            source="default",
            status="ACTIVE",
        )
        driver.create_machine(machine, [root_vol, data_vol], [port])
        calls.clear()

        driver.delete_machine(machine, delete_volumes=True)

        assert list(driver.list_volumes()) == []
        stopped_units = {
            c[-1] for c in calls if c[:3] == ["systemctl", "disable", "--now"]
        }
        assert stopped_units == {
            f"rawstor-vhost@{root_vol.uuid}",
            f"rawstor-vhost@{data_vol.uuid}",
        }


class TestResizeVolume:
    def test_raises_not_supported(self, tmp_path):
        driver = _driver(tmp_path)
        volume = pool_base.MachineVolume(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            size=1,
            storage_location=_rawstor_location(tmp_path),
        )

        with pytest.raises(pool_base.VolumeResizeNotSupportedError):
            driver.resize_volume(volume)


@pytest.mark.parametrize(
    "location",
    ["mds://host:7776/\nUser=root", 'mds://host:7776/"', "mds://host:7776/%i"],
)
def test_vhost_dropin_rejects_service_injection(tmp_path, location):
    driver = _driver(tmp_path)
    with pytest.raises(ValueError, match="Invalid RawStor storage location"):
        driver._write_remote_location_drop_in(sys_uuid.uuid4(), location)


def test_local_disk_machine_is_also_prepared_for_remote_hotplug(tmp_path):
    driver = _driver(tmp_path)
    domain = mock.MagicMock()
    machine = pool_base.Machine(
        uuid=sys_uuid.uuid4(),
        project_id=sys_uuid.uuid4(),
        name="local",
        cores=1,
        ram=512,
    )
    driver._add_volumes_to_domain(domain, machine, [])
    domain.set_shared_memory.assert_called_once()


def test_missing_vhost_template_does_not_block_object_cleanup(tmp_path, monkeypatch):
    driver = _driver(tmp_path)
    _redirect_vhost_drop_in(monkeypatch, driver, tmp_path)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0, stdout="not-found\n"
        ),
    )
    stop = mock.MagicMock()
    monkeypatch.setattr(subprocess, "check_call", stop)
    driver._stop_vhost(sys_uuid.uuid4())
    stop.assert_not_called()


def test_qcow2_discovery_does_not_require_rawstor_binding(tmp_path, monkeypatch):
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location(
        "optional_rawstor_hyper", exordos_hyper.__file__
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "rawstor", None)
    spec.loader.exec_module(module)
    driver = module.ExordosLocalHyperDriver(
        pool_base.MachinePool(
            uuid=sys_uuid.uuid4(),
            name="local",
            driver_spec=pool_base.ExordosLocalHyperDriverSpec(
                connection_uri="test:///default", node=sys_uuid.uuid4(), storage_pool=[]
            ),
        )
    )
    assert driver.list_volumes() == []
    with pytest.raises(RuntimeError, match="RawStor"):
        module._rawstor_module()


@pytest.mark.parametrize(
    "operation", ["list_pool_resources", "list_volumes", "get_qcow2", "get_rawstor"]
)
def test_mixed_disk_observation_reads_each_libvirt_snapshot_once(
    tmp_path, monkeypatch, request, operation
):
    base_driver, machine, local_volume = (
        TestForeignVolumes()._foreign_machine_and_volume("default-pool")
    )
    driver = _driver(tmp_path, storage_pool="default-pool")
    request.addfinalizer(base_driver._client.close)
    request.addfinalizer(driver._client.close)
    remote_uuid = sys_uuid.uuid4()
    domains = []
    for domain in driver._client.listAllDomains():
        if domain.UUIDString() != str(machine.uuid):
            continue
        observed = mock.MagicMock(wraps=domain)
        root = ET.fromstring(domain.XMLDesc())
        if domain.UUIDString() == str(machine.uuid):
            disk = ET.SubElement(
                root.find("devices"), "disk", type="vhostuser", device="disk"
            )
            ET.SubElement(disk, "source", path=driver._socket_path(remote_uuid))
        observed.XMLDesc.return_value = ET.tostring(root, encoding="unicode")
        domains.append(observed)
    storage_pool = mock.MagicMock(
        wraps=driver._client.storagePoolLookupByName("default-pool")
    )
    client = mock.MagicMock(wraps=driver._client)
    client.listAllDomains.return_value = domains
    client.storagePoolLookupByName.return_value = storage_pool
    monkeypatch.setattr(driver, "_client_instance", client)
    monkeypatch.setattr(
        driver,
        "_read_remote_location",
        lambda uuid: "mds://core:7776/" if uuid == remote_uuid else None,
    )
    target = mock.MagicMock()
    target.spec.return_value.size = 1 << 30
    monkeypatch.setattr(exordos_hyper.rawstor, "Target", lambda uri: target)

    for cycle in (1, 2):
        if operation == "list_pool_resources":
            _, _, machines, volumes = driver.list_pool_resources()
            assert machine.uuid in {model.uuid for model, _ in machines}
            assert storage_pool.info.call_count == cycle
        elif operation == "list_volumes":
            volumes = driver.list_volumes(machine)
        else:
            uuid = local_volume.uuid if operation == "get_qcow2" else remote_uuid
            volumes = [driver.get_volume(uuid)]
        by_uuid = {volume.uuid: volume for volume in volumes}
        expected = (
            {local_volume.uuid, remote_uuid}
            if operation.startswith("list_")
            else {uuid}
        )
        assert expected <= by_uuid.keys()
        for uuid in expected:
            assert by_uuid[uuid].machine == machine.uuid
            assert by_uuid[uuid].index == (0 if uuid == local_volume.uuid else 1)
        assert client.listAllDomains.call_count == cycle
        for domain in domains:
            expected_reads = [mock.call()]
            if domain.isPersistent():
                expected_reads.append(
                    mock.call(exordos_hyper.libvirt.VIR_DOMAIN_XML_INACTIVE)
                )
            assert domain.XMLDesc.call_args_list == expected_reads * cycle
        if operation != "get_rawstor":
            assert client.storagePoolLookupByName.call_count == cycle
            assert storage_pool.listAllVolumes.call_count == cycle
    assert base_driver is not None  # Keep the test hypervisor alive.


@pytest.fixture
def resize_environment(tmp_path, monkeypatch):
    driver = _driver(tmp_path)
    _redirect_vhost_drop_in(monkeypatch, driver, tmp_path)
    _no_op_systemctl(monkeypatch)
    monkeypatch.setattr(driver, "_domains_with_xml", lambda: ())
    volume = pool_base.MachineVolume(
        uuid=sys_uuid.uuid4(),
        project_id=sys_uuid.uuid4(),
        size=3,
        storage_location="mds://core:7776/",
    )
    driver._write_remote_location_drop_in(volume.uuid, driver._rawstor_address(volume))
    size = {"bytes": 3 << 30}
    target = mock.MagicMock()
    target.spec.side_effect = lambda: types.SimpleNamespace(
        size=size["bytes"], chunk_size=1 << 30
    )
    target.resize.side_effect = lambda value: size.update(bytes=value)
    monkeypatch.setattr(exordos_hyper.rawstor, "Target", lambda uri: target)
    run = mock.MagicMock(return_value=subprocess.CompletedProcess([], 0))
    notify = mock.MagicMock()
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "check_call", notify)
    return types.SimpleNamespace(
        driver=driver,
        volume=volume,
        target=target,
        size=size,
        run=run,
        notify=notify,
    )


def test_resize_mds_disk_notifies_live_vhost_without_restart(resize_environment):
    env = resize_environment
    env.driver.resize_volume(env.volume)
    env.target.resize.assert_not_called()
    env.notify.assert_called_once_with(
        [
            "systemctl",
            "kill",
            "--kill-whom=main",
            "--signal=HUP",
            env.driver._vhost_unit(env.volume.uuid),
        ]
    )
    assert env.driver.get_volume(env.volume.uuid).size == 3


def test_resize_inactive_vhost_does_not_start_it(resize_environment):
    env = resize_environment
    env.run.return_value.returncode = 3
    env.driver.resize_volume(env.volume)
    env.notify.assert_not_called()
    assert env.size["bytes"] == 3 << 30


@pytest.mark.parametrize("size,chunk_size", [(1, 1 << 30), (3, 2 << 30)])
def test_resize_rejects_shrink_and_partial_chunks(resize_environment, size, chunk_size):
    env = resize_environment
    env.volume.size = size
    env.target.spec.side_effect = lambda: types.SimpleNamespace(
        size=2 << 30, chunk_size=chunk_size
    )
    with pytest.raises(ValueError, match="whole chunks"):
        env.driver.resize_volume(env.volume)
    env.target.resize.assert_not_called()


@pytest.mark.parametrize("discovery", ["get", "list"])
def test_discovery_retries_notification_after_agent_restart(
    resize_environment, tmp_path, monkeypatch, discovery
):
    env = resize_environment
    env.notify.side_effect = subprocess.CalledProcessError(1, ["systemctl", "kill"])
    with pytest.raises(subprocess.CalledProcessError):
        env.driver.resize_volume(env.volume)
    assert env.size["bytes"] == 3 << 30
    env.notify.side_effect = None
    restarted = _driver(tmp_path)
    _redirect_vhost_drop_in(monkeypatch, restarted, tmp_path)
    monkeypatch.setattr(restarted, "_domains_with_xml", lambda: ())
    if discovery == "get":
        actual = restarted.get_volume(env.volume.uuid)
    else:
        domain = types.SimpleNamespace(UUIDString=lambda: str(sys_uuid.uuid4()))
        monkeypatch.setattr(
            restarted,
            "_rawstor_attachments",
            lambda domains: {env.volume.uuid: (domain, 0)},
        )
        [actual] = restarted._list_rawstor_volumes(())
    assert actual.size == 3
    env.target.resize.assert_not_called()


def test_hypervisor_waits_for_core_grow_before_notifying_vhost(resize_environment):
    env = resize_environment
    env.size["bytes"] = 2 << 30
    with pytest.raises(RuntimeError, match="Core agent"):
        env.driver.resize_volume(env.volume)
    env.target.resize.assert_not_called()
    env.notify.assert_not_called()
    assert env.driver.get_volume(env.volume.uuid).size == 2
    env.size["bytes"] = 3 << 30
    assert env.driver.get_volume(env.volume.uuid).size == 3
    assert env.notify.call_count == 2


def test_resize_retries_when_systemd_state_is_unavailable(resize_environment):
    env = resize_environment
    env.run.return_value.returncode = 1
    with pytest.raises(subprocess.CalledProcessError):
        env.driver.resize_volume(env.volume)
    env.notify.assert_not_called()
    env.run.return_value.returncode = 0
    assert env.driver.get_volume(env.volume.uuid).size == 3


def test_concurrent_discovery_keeps_resized_volume(resize_environment, monkeypatch):
    from concurrent import futures
    import threading

    env = resize_environment
    barrier = threading.Barrier(2)

    original_spec = env.target.spec.side_effect

    def spec():
        barrier.wait(timeout=5)
        return original_spec()

    env.target.spec.side_effect = spec
    domain = types.SimpleNamespace(UUIDString=lambda: str(sys_uuid.uuid4()))
    monkeypatch.setattr(
        env.driver,
        "_rawstor_attachments",
        lambda domains: {env.volume.uuid: (domain, 0)},
    )
    with futures.ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(lambda _: env.driver._list_rawstor_volumes(()), range(2))
        )
    assert [len(result) for result in results] == [1, 1]
    assert all(result[0].size == 3 for result in results)


@pytest.mark.parametrize("discovery", ["get", "list"])
def test_notification_failure_does_not_block_discovery(
    resize_environment, monkeypatch, discovery
):
    env = resize_environment
    second = sys_uuid.uuid4()
    for identifier in (env.volume.uuid, second):
        env.driver._write_remote_location_drop_in(
            identifier, env.driver._rawstor_address(env.volume)
        )
    domain = types.SimpleNamespace(UUIDString=lambda: str(sys_uuid.uuid4()))
    monkeypatch.setattr(
        env.driver,
        "_rawstor_attachments",
        lambda _: {
            env.volume.uuid: (domain, 0),
            second: (domain, 1),
        },
    )
    env.notify.reset_mock()
    env.notify.side_effect = subprocess.CalledProcessError(1, ["systemctl", "kill"])
    if discovery == "get":
        assert env.driver.get_volume(env.volume.uuid).size == 3
    else:
        actual = env.driver._list_rawstor_volumes(())
        assert {v.uuid for v in actual} == {env.volume.uuid, second}
        assert all(v.size == 3 for v in actual)
    env.notify.side_effect = None
    assert env.driver.get_volume(env.volume.uuid).size == 3
    count = env.notify.call_count
    assert env.driver.get_volume(env.volume.uuid).size == 3
    assert env.notify.call_count == count  # Only successful notifications are cached.


def test_discovery_reports_actual_size_without_marker_files(resize_environment):
    env = resize_environment
    env.size["bytes"] = 4 << 30
    assert env.driver.get_volume(env.volume.uuid).size == 4
    directory = env.driver._vhost_drop_in_dir(env.volume.uuid)
    assert not os.path.exists(os.path.join(directory, "resize-pending"))
    assert not os.path.exists(os.path.join(directory, "observed-size"))


def _power_domain(driver, monkeypatch, *, active, shared, volume_uuid=None):
    memory = (
        '<memoryBacking><source type="memfd"/><access mode="shared"/></memoryBacking>'
        if shared
        else ""
    )
    disk = (
        f'<disk type="vhostuser" device="disk"><source type="unix" path="{driver._socket_path(volume_uuid)}"/></disk>'
        if volume_uuid
        else ""
    )
    xml = f"<domain><name>legacy</name><metadata><marker>keep</marker></metadata>{memory}<devices>{disk}</devices></domain>"
    domain = mock.MagicMock()
    domain.XMLDesc.return_value = xml
    domain.isActive.return_value = active
    domain.state.return_value = (exordos_hyper.libvirt.VIR_DOMAIN_SHUTOFF, 0)
    client = mock.MagicMock()
    client.lookupByUUIDString.return_value = domain
    client.defineXML.return_value = domain
    monkeypatch.setattr(driver, "_client_instance", client, raising=False)
    return domain, client


@pytest.mark.parametrize("shared", [False, True])
def test_cold_start_prepares_legacy_memory_and_starts_backend_first(
    tmp_path, monkeypatch, shared
):
    driver = _driver(tmp_path)
    volume_uuid = sys_uuid.uuid4()
    domain, client = _power_domain(
        driver, monkeypatch, active=False, shared=shared, volume_uuid=volume_uuid
    )
    monkeypatch.setattr(
        driver, "_read_remote_location", lambda uuid: "mds://core:7776/"
    )
    order = []
    monkeypatch.setattr(driver, "_start_vhost", lambda uuid: order.append(uuid))
    domain.create.side_effect = lambda: order.append("qemu")
    driver.start_machine(types.SimpleNamespace(uuid=sys_uuid.uuid4()))
    assert order == [volume_uuid, "qemu"]
    if not shared:
        root = ET.fromstring(client.defineXML.call_args.args[0])
        assert root.find("memoryBacking/source").get("type") == "memfd"
        assert root.find("memoryBacking/access").get("mode") == "shared"
        assert root.find("metadata/marker").text == "keep"
    else:
        client.defineXML.assert_not_called()


def test_backend_start_failure_prevents_qemu_start(tmp_path, monkeypatch):
    driver = _driver(tmp_path)
    volume_uuid = sys_uuid.uuid4()
    domain, _ = _power_domain(
        driver, monkeypatch, active=False, shared=True, volume_uuid=volume_uuid
    )
    monkeypatch.setattr(
        driver, "_read_remote_location", lambda uuid: "mds://core:7776/"
    )
    monkeypatch.setattr(
        driver,
        "_start_vhost",
        mock.MagicMock(side_effect=RuntimeError("backend unavailable")),
    )
    with pytest.raises(RuntimeError, match="backend unavailable"):
        driver.start_machine(types.SimpleNamespace(uuid=sys_uuid.uuid4()))
    domain.create.assert_not_called()


def test_missing_backend_configuration_does_not_start_default_target(
    tmp_path, monkeypatch
):
    driver = _driver(tmp_path)
    domain, _ = _power_domain(
        driver, monkeypatch, active=False, shared=True, volume_uuid=sys_uuid.uuid4()
    )
    monkeypatch.setattr(driver, "_read_remote_location", lambda uuid: None)
    backend = mock.MagicMock()
    monkeypatch.setattr(driver, "_start_vhost", backend)
    with pytest.raises(RuntimeError, match="Missing RawStor backend configuration"):
        driver.start_machine(types.SimpleNamespace(uuid=sys_uuid.uuid4()))
    backend.assert_not_called()
    domain.create.assert_not_called()


@pytest.mark.parametrize("active,shared", [(False, False), (True, False), (True, True)])
def test_hotplug_upgrades_only_stopped_legacy_domains(
    tmp_path, monkeypatch, active, shared
):
    driver = _driver(tmp_path)
    domain, client = _power_domain(driver, monkeypatch, active=active, shared=shared)
    _no_op_systemctl(monkeypatch)
    backend = mock.MagicMock()
    monkeypatch.setattr(driver, "_start_vhost", backend)
    volume = pool_base.MachineVolume(
        uuid=sys_uuid.uuid4(),
        project_id=sys_uuid.uuid4(),
        machine=sys_uuid.uuid4(),
        storage_location="mds://core:7776/",
    )
    if active and not shared:
        with pytest.raises(RuntimeError, match="Shut down and start"):
            driver.attach_volume(volume)
        backend.assert_not_called()
        client.defineXML.assert_not_called()
        domain.attachDeviceFlags.assert_not_called()
        return
    driver.attach_volume(volume)
    flags = domain.attachDeviceFlags.call_args.args[1]
    assert flags == (
        exordos_hyper.libvirt.VIR_DOMAIN_AFFECT_CONFIG
        | (exordos_hyper.libvirt.VIR_DOMAIN_AFFECT_LIVE if active else 0)
    )
    assert client.defineXML.called is (not shared)


def test_paused_vm_restarts_backend_before_resume(tmp_path, monkeypatch):
    driver = _driver(tmp_path)
    volume_uuid = sys_uuid.uuid4()
    domain, client = _power_domain(
        driver, monkeypatch, active=True, shared=True, volume_uuid=volume_uuid
    )
    domain.state.return_value = (exordos_hyper.libvirt.VIR_DOMAIN_PAUSED, 0)
    monkeypatch.setattr(
        driver, "_read_remote_location", lambda uuid: "mds://core:7776/"
    )
    order = []
    monkeypatch.setattr(driver, "_start_vhost", lambda uuid: order.append(uuid))
    domain.resume.side_effect = lambda: order.append("resume")
    driver.start_machine(types.SimpleNamespace(uuid=sys_uuid.uuid4()))
    assert order == [volume_uuid, "resume"]
    client.defineXML.assert_not_called()
    domain.create.assert_not_called()


def test_start_ignores_unrelated_vhost_socket(tmp_path, monkeypatch):
    driver = _driver(tmp_path)
    domain, _ = _power_domain(
        driver, monkeypatch, active=False, shared=True, volume_uuid=sys_uuid.uuid4()
    )
    domain.XMLDesc.return_value = domain.XMLDesc.return_value.replace(
        "/run/rawstor/", "/run/other/"
    )
    backend = mock.MagicMock()
    monkeypatch.setattr(driver, "_start_vhost", backend)
    driver.start_machine(types.SimpleNamespace(uuid=sys_uuid.uuid4()))
    backend.assert_not_called()
    domain.create.assert_called_once()


@pytest.mark.parametrize("active", [False, True])
def test_detach_uses_live_flags_only_for_running_domains(tmp_path, monkeypatch, active):
    driver = _driver(tmp_path)
    volume_uuid = sys_uuid.uuid4()
    domain, _ = _power_domain(
        driver, monkeypatch, active=active, shared=True, volume_uuid=volume_uuid
    )
    stopped = mock.MagicMock()
    monkeypatch.setattr(driver, "_stop_vhost", stopped)
    volume = pool_base.MachineVolume(
        uuid=volume_uuid,
        project_id=sys_uuid.uuid4(),
        machine=sys_uuid.uuid4(),
        storage_location="mds://core:7776/",
    )
    driver.detach_volume(volume)
    flags = domain.detachDeviceFlags.call_args.args[1]
    assert flags == (
        exordos_hyper.libvirt.VIR_DOMAIN_AFFECT_CONFIG
        | (exordos_hyper.libvirt.VIR_DOMAIN_AFFECT_LIVE if active else 0)
    )
    stopped.assert_called_once_with(volume_uuid)


@pytest.mark.parametrize(
    "endpoint", ["mds://core:7776/", "ost://host:7777", "file:///data/ost"]
)
def test_project_id_becomes_account_in_every_rawstor_uri(tmp_path, endpoint):
    driver = _driver(tmp_path)
    volume = pool_base.MachineVolume(
        project_id=sys_uuid.uuid4(), storage_location=endpoint
    )
    address = driver._rawstor_address(volume)
    assert exordos_hyper.rawstor.Target(
        driver._target_uri(volume.uuid, address)
    ).account == str(volume.project_id)
    assert driver._project_from_location(address) == volume.project_id


def test_nil_project_preserved_in_location(tmp_path):
    driver = _driver(tmp_path)
    volume = pool_base.MachineVolume(
        project_id=sys_uuid.UUID(int=0), storage_location="mds://core:7776/"
    )
    address = driver._rawstor_address(volume)
    assert address == f"mds://{volume.project_id}@core:7776/"
    assert driver._project_from_location(address) == volume.project_id


def test_hypervisor_never_creates_accounts_or_objects(tmp_path, monkeypatch):
    driver = _driver(tmp_path)
    _no_op_systemctl(monkeypatch)
    _redirect_vhost_drop_in(monkeypatch, driver, tmp_path)
    project = sys_uuid.uuid4()
    volume = pool_base.MachineVolume(
        project_id=project, storage_location="mds://core:7776/", size=1
    )
    location_factory = mock.MagicMock()

    target = mock.MagicMock()
    target.spec.return_value = types.SimpleNamespace(size=1 << 30)
    monkeypatch.setattr(exordos_hyper.rawstor, "Location", location_factory)
    factory = mock.MagicMock(return_value=target)
    monkeypatch.setattr(exordos_hyper.rawstor, "Target", factory)
    driver.create_volume(volume)
    location_factory.assert_not_called()
    target.create.assert_not_called()
    factory.assert_called_once_with(f"mds://{project}@core:7776/{volume.uuid}")
    restored = _driver(tmp_path)
    _redirect_vhost_drop_in(monkeypatch, restored, tmp_path)
    recovered = restored.get_volume(volume.uuid)
    assert recovered.project_id == project


def test_remote_client_selects_insecure_before_using_bindings(monkeypatch):
    module = types.SimpleNamespace(initialize=mock.MagicMock())
    monkeypatch.setattr(exordos_hyper, "rawstor", module)
    assert exordos_hyper._rawstor_module() is module
    module.initialize.assert_called_once_with(insecure=True)


@pytest.mark.parametrize("project", [sys_uuid.UUID(int=0), sys_uuid.uuid4()])
@pytest.mark.parametrize("operation", ["detach", "delete"])
def test_failed_vhost_stop_retries_after_inventory_refresh(
    tmp_path, monkeypatch, file_objects, project, operation
):
    driver = _driver(tmp_path)
    calls = _no_op_systemctl(monkeypatch)
    volume = pool_base.MachineVolume(
        uuid=sys_uuid.uuid4(),
        project_id=project,
        size=1,
        machine=sys_uuid.uuid4(),
        storage_location="mds://core:7776/",
    )
    file_objects(driver, volume)
    driver._write_remote_location_drop_in(volume.uuid, driver._rawstor_address(volume))
    domain, _ = _power_domain(
        driver, monkeypatch, active=False, shared=True, volume_uuid=volume.uuid
    )
    meta = pool_base.MetaVolume(
        uuid=volume.uuid,
        pool=sys_uuid.uuid4(),
        project_id=project,
        storage_location=volume.storage_location,
        size=1,
    )
    pool = mock.Mock(dp_volume_map={volume.uuid: volume})
    pool.load_driver.return_value = driver
    disable = ["systemctl", "disable", "--now", driver._vhost_unit(volume.uuid)]
    with mock.patch.object(
        subprocess, "check_call", side_effect=subprocess.CalledProcessError(1, disable)
    ) as failed:
        if operation == "delete":
            with pytest.raises(subprocess.CalledProcessError):
                meta.delete_from_dp(pool)
            failed.assert_called_once_with(disable)
        else:
            meta.update_on_dp(pool)
            assert meta.status == "ERROR"
            assert meta.machine is None
            failed.assert_any_call(disable)
    domain.detachDeviceFlags.assert_called_once()
    assert driver._read_remote_location(volume.uuid)

    # A new driver sees no attached disk after libvirt completed the detach.
    restarted = _driver(tmp_path)
    monkeypatch.setattr(restarted, "_domains_with_xml", lambda: ())
    pool.load_driver.return_value = restarted
    pool.dp_volume_map = {v.uuid: v for v in restarted.list_volumes()}
    assert not pool.dp_volume_map
    calls.append(["systemctl", "enable", "--now", driver._vhost_unit(volume.uuid)])
    with mock.patch.object(
        subprocess, "check_call", side_effect=subprocess.CalledProcessError(1, disable)
    ) as failed:
        restarted.reconcile_vhosts()
        failed.assert_called_once_with(disable)
    restarted.reconcile_vhosts()
    meta.restore_from_dp(pool)
    assert meta.status == "ACTIVE"
    assert calls.count(disable) == 1
    assert meta.machine is None
    assert restarted._read_remote_location(volume.uuid)
    meta.restore_from_dp(pool)
    assert calls.count(disable) == 1
    meta.delete_from_dp(pool)
    assert restarted._read_remote_location(volume.uuid) is None
    with pytest.raises(pool_base.ua_driver_exc.ResourceNotFound):
        meta.restore_from_dp(pool)


@pytest.mark.parametrize("timeout", [False, True])
def test_rejected_attach_retries_vhost_cleanup(
    tmp_path, monkeypatch, file_objects, timeout
):
    driver = _driver(tmp_path)
    calls = _no_op_systemctl(monkeypatch)
    volume = pool_base.MachineVolume(
        uuid=sys_uuid.uuid4(),
        project_id=sys_uuid.uuid4(),
        size=1,
        machine=sys_uuid.uuid4(),
        storage_location="mds://core:7776/",
    )
    file_objects(driver, volume)
    domain, _ = _power_domain(driver, monkeypatch, active=False, shared=True)
    monkeypatch.setattr(driver, "_wait_for_socket", lambda path: None)
    error = exordos_hyper.libvirt.libvirtError("attach rejected")
    monkeypatch.setattr(
        error, "get_error_code", lambda: exordos_hyper.libvirt.VIR_ERR_OPERATION_INVALID
    )
    domain.attachDeviceFlags.side_effect = error
    if timeout:
        monkeypatch.setattr(
            driver, "_wait_for_socket", mock.Mock(side_effect=TimeoutError)
        )
    with pytest.raises(
        TimeoutError if timeout else pool_base.VolumeAlreadyAttachedError
    ):
        driver.attach_volume(volume)
    assert domain.attachDeviceFlags.called is (not timeout)

    disable = ["systemctl", "disable", "--now", driver._vhost_unit(volume.uuid)]
    assert disable not in calls
    restarted = _driver(tmp_path)
    monkeypatch.setattr(restarted, "_domains_with_xml", lambda: ())
    assert restarted.get_volume(volume.uuid).machine is None
    assert disable not in calls
    restarted.reconcile_vhosts()
    restarted.reconcile_vhosts()
    assert calls.count(disable) == 1


@pytest.mark.parametrize("timeout", [False, True])
def test_failed_reattach_keeps_volume_visible_until_cleanup(
    tmp_path, monkeypatch, file_objects, timeout
):
    driver = _driver(tmp_path)
    calls = _no_op_systemctl(monkeypatch)
    volume = pool_base.MachineVolume(
        uuid=sys_uuid.uuid4(),
        project_id=sys_uuid.uuid4(),
        size=1,
        index=1,
        machine=sys_uuid.uuid4(),
        storage_location="mds://core:7776/",
    )
    target = file_objects(driver, volume)
    driver._write_remote_location_drop_in(volume.uuid, driver._rawstor_address(volume))
    old, _ = _power_domain(
        driver, monkeypatch, active=False, shared=True, volume_uuid=volume.uuid
    )
    new, client = _power_domain(driver, monkeypatch, active=False, shared=True)
    client.lookupByUUIDString.side_effect = [old, new]
    monkeypatch.setattr(driver, "_domains_with_xml", lambda: ())
    monkeypatch.setattr(
        driver,
        "_wait_for_socket",
        mock.Mock(side_effect=TimeoutError if timeout else None),
    )
    error = exordos_hyper.libvirt.libvirtError("attach rejected")
    monkeypatch.setattr(
        error, "get_error_code", lambda: exordos_hyper.libvirt.VIR_ERR_OPERATION_INVALID
    )
    new.attachDeviceFlags.side_effect = error
    meta = pool_base.MetaVolume(
        uuid=volume.uuid,
        pool=sys_uuid.uuid4(),
        project_id=volume.project_id,
        machine=sys_uuid.uuid4(),
        storage_location=volume.storage_location,
        size=1,
        index=1,
    )
    pool = mock.Mock(dp_volume_map={volume.uuid: volume})
    pool.load_driver.return_value = driver
    disable = ["systemctl", "disable", "--now", driver._vhost_unit(volume.uuid)]

    def fail_second_stop(cmd):
        if cmd == disable and disable in calls:
            raise subprocess.CalledProcessError(1, cmd)
        calls.append(cmd)

    with mock.patch.object(subprocess, "check_call", side_effect=fail_second_stop):
        meta.update_on_dp(pool)
        old.detachDeviceFlags.assert_called_once()
        assert new.attachDeviceFlags.called is (not timeout)
        assert meta.to_ua_resource("pool_volume").value["status"] == (
            "ERROR" if timeout else "ACTIVE"
        )
        assert meta.machine is None
        target.spec.side_effect = ConnectionRefusedError()
        driver.reconcile_vhosts()
        assert calls.count(disable) == 1
    driver.reconcile_vhosts()
    target.spec.side_effect = None
    meta.restore_from_dp(pool)
    assert meta.status == "ACTIVE"
    assert meta.machine is None
    assert calls.count(disable) == 2


@pytest.mark.parametrize("fail_stop", [False, True])
@pytest.mark.parametrize("timeout", [False, True])
def test_create_failure_preserves_metadata_for_cleanup(
    tmp_path, monkeypatch, file_objects, fail_stop, timeout
):
    agent = pool_base.PoolAgentDriver(meta_file=str(tmp_path / "meta.json"))
    agent.start()
    pool = pool_base.MetaPool(
        uuid=sys_uuid.uuid4(), driver_spec=pool_base.DummyPoolDriverSpec()
    )
    agent.create(pool.to_ua_resource("pool"))
    volume = pool_base.MetaVolume(
        uuid=sys_uuid.uuid4(),
        project_id=sys_uuid.uuid4(),
        pool=pool.uuid,
        size=1,
        machine=sys_uuid.uuid4(),
        index=1,
        storage_location="mds://core:7776/",
    )
    resource = volume.to_ua_resource("pool_volume")
    driver = _driver(tmp_path)
    file_objects(driver, volume)
    domain, _ = _power_domain(driver, monkeypatch, active=False, shared=True)
    monkeypatch.setattr(driver, "_domains_with_xml", lambda: ())
    monkeypatch.setattr(
        driver,
        "_wait_for_socket",
        mock.Mock(side_effect=TimeoutError if timeout else None),
    )
    domain.attachDeviceFlags.side_effect = exordos_hyper.libvirt.libvirtError(
        "attach failed"
    )
    monkeypatch.setattr(pool_base.MetaPool, "load_driver", lambda self: driver)
    agent._coordinator_storage["pool"][pool.uuid].dp_machine_map[volume.machine] = (
        mock.Mock()
    )
    calls = _no_op_systemctl(monkeypatch)
    disable = ["systemctl", "disable", "--now", driver._vhost_unit(volume.uuid)]

    def systemctl(cmd):
        if cmd == disable and fail_stop:
            raise subprocess.CalledProcessError(1, cmd)
        calls.append(cmd)

    with mock.patch.object(subprocess, "check_call", side_effect=systemctl):
        created = agent.create(resource)
        assert created.value["status"] == "ERROR"
        assert created.value["machine"] is None
        driver.reconcile_vhosts()
        assert calls.count(disable) == (0 if fail_stop else 1)
        assert domain.attachDeviceFlags.called is (not timeout)
    driver.reconcile_vhosts()
    assert agent.get(resource).value["status"] == "ACTIVE"
    assert calls.count(disable) == 1


@pytest.mark.parametrize("attached", [False, True])
def test_interrupted_first_attach_recovered_without_desired_volume(
    tmp_path, monkeypatch, file_objects, attached
):
    path = str(tmp_path / "meta.json")
    agent = pool_base.PoolAgentDriver(meta_file=path)
    agent.start()
    pool = pool_base.MetaPool(
        uuid=sys_uuid.uuid4(), driver_spec=pool_base.DummyPoolDriverSpec()
    )
    agent.create(pool.to_ua_resource("pool"))
    volume = pool_base.MetaVolume(
        uuid=sys_uuid.uuid4(),
        project_id=sys_uuid.UUID(int=0),
        pool=pool.uuid,
        size=1,
        machine=sys_uuid.uuid4(),
        index=1,
        storage_location="mds://core:7776/",
    )
    driver = _driver(tmp_path)
    file_objects(driver, volume)
    domain, _ = _power_domain(driver, monkeypatch, active=False, shared=True)
    monkeypatch.setattr(driver, "_wait_for_socket", mock.Mock(side_effect=SystemExit))
    monkeypatch.setattr(pool_base.MetaPool, "load_driver", lambda self: driver)
    agent._coordinator_storage["pool"][pool.uuid].dp_machine_map[volume.machine] = (
        mock.Mock()
    )
    calls = _no_op_systemctl(monkeypatch)
    with pytest.raises(SystemExit):
        agent.create(volume.to_ua_resource("pool_volume"))
    domain.attachDeviceFlags.assert_not_called()
    assert ["systemctl", "enable", "--now", driver._vhost_unit(volume.uuid)] in calls

    # No finalize, no desired volume and no in-memory state from the old agent.
    assert not os.path.exists(path)
    restarted = pool_base.PoolAgentDriver(meta_file=str(tmp_path / "restart.json"))
    restarted.start()
    driver = _driver(tmp_path)
    domain, _ = _power_domain(
        driver, monkeypatch, active=False, shared=True, volume_uuid=volume.uuid
    )
    domain.UUIDString.return_value = str(volume.machine)
    domains = [(domain, ET.fromstring(domain.XMLDesc()))] if attached else []
    monkeypatch.setattr(driver, "_domains_with_xml", lambda: domains)
    restarted._coordinator_storage["pool"][pool.uuid] = pool_base.MetaPool(
        uuid=pool.uuid, driver_spec=driver._spec
    )
    restarted.finalize()
    disable = ["systemctl", "disable", "--now", driver._vhost_unit(volume.uuid)]
    assert calls.count(disable) == (0 if attached else 1)
    assert driver._read_remote_location(volume.uuid)


@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.parametrize("persistent_only", [False, True])
def test_delete_waits_for_confirmed_detachment(
    tmp_path, monkeypatch, file_objects, refused, persistent_only
):
    driver = _driver(tmp_path)
    calls = _no_op_systemctl(monkeypatch)
    meta = pool_base.MetaVolume(
        uuid=sys_uuid.uuid4(),
        pool=sys_uuid.uuid4(),
        project_id=sys_uuid.UUID(int=0),
        machine=sys_uuid.uuid4(),
        storage_location="mds://core:7776/",
        size=1,
        index=1,
    )
    volume = meta._to_dp_volume()
    file_objects(driver, volume)
    driver.create_volume(volume)
    domain, _ = _power_domain(
        driver, monkeypatch, active=True, shared=True, volume_uuid=volume.uuid
    )
    domain.isPersistent.return_value = True
    # Power off after detach and before the independent configuration check.
    domain.isActive.side_effect = [True, False]
    xml = domain.XMLDesc.return_value
    empty = "<domain><devices/></domain>"
    live = empty if persistent_only else xml
    monkeypatch.setattr(
        driver, "_domains_with_xml", lambda: [(domain, ET.fromstring(live))]
    )
    if refused:
        error = exordos_hyper.libvirt.libvirtError("detach refused")
        monkeypatch.setattr(
            error,
            "get_error_code",
            lambda: exordos_hyper.libvirt.VIR_ERR_OPERATION_INVALID,
        )
        domain.detachDeviceFlags.side_effect = error
    pool = mock.Mock(dp_volume_map={volume.uuid: volume})
    pool.load_driver.return_value = driver
    calls.clear()
    with pytest.raises(OSError, match=str(volume.uuid)) as exc:
        meta.delete_from_dp(pool)
    assert exc.value.errno == errno.EBUSY
    assert not calls
    assert driver._read_remote_location(volume.uuid)

    live = empty
    domain.XMLDesc.return_value = empty
    meta.delete_from_dp(pool)
    assert (
        calls.count(["systemctl", "disable", "--now", driver._vhost_unit(volume.uuid)])
        == 1
    )
    assert driver._read_remote_location(volume.uuid) is None


def test_interrupted_domain_creation_recovers_root_and_data_disks(
    tmp_path, monkeypatch, file_objects
):
    path = str(tmp_path / "meta.json")
    agent = pool_base.PoolAgentDriver(meta_file=path)
    agent.start()
    pool = pool_base.MetaPool(
        uuid=sys_uuid.uuid4(), driver_spec=pool_base.DummyPoolDriverSpec()
    )
    agent.create(pool.to_ua_resource("pool"))
    actual = agent._coordinator_storage["pool"][pool.uuid]
    actual.avail_cores = 4
    actual.avail_ram = 4096
    project = sys_uuid.UUID(int=0)
    machine = pool_base.MetaMachine(
        uuid=sys_uuid.uuid4(),
        pool=pool.uuid,
        project_id=project,
        name="vm",
        cores=1,
        ram=512,
        port_info={"mac": "52:54:00:11:22:33", "source": "default"},
    )
    driver = _driver(tmp_path)
    monkeypatch.setattr(pool_base.MetaPool, "load_driver", lambda self: driver)
    calls = _no_op_systemctl(monkeypatch)
    volumes = []
    for index in range(2):
        volume = pool_base.MetaVolume(
            uuid=sys_uuid.uuid4(),
            project_id=project,
            pool=pool.uuid,
            size=1,
            machine=machine.uuid,
            index=index,
            storage_location="mds://core:7776/",
        )
        file_objects(driver, volume)
        agent.create(volume.to_ua_resource("pool_volume"))
        volumes.append(volume.uuid)
    monkeypatch.setattr(
        driver, "_wait_for_socket", mock.Mock(side_effect=[None, SystemExit])
    )
    with pytest.raises(SystemExit):
        agent.create(machine.to_ua_resource("pool_machine"))
    for uid in volumes:
        assert ["systemctl", "enable", "--now", driver._vhost_unit(uid)] in calls

    assert not os.path.exists(path)
    restarted = pool_base.PoolAgentDriver(meta_file=str(tmp_path / "restart.json"))
    restarted.start()
    driver = _driver(tmp_path)
    restarted._coordinator_storage["pool"][pool.uuid] = pool_base.MetaPool(
        uuid=pool.uuid, driver_spec=driver._spec
    )
    restarted.finalize()
    for uid in volumes:
        assert (
            calls.count(["systemctl", "disable", "--now", driver._vhost_unit(uid)]) == 1
        )


@pytest.mark.parametrize("operation", ["detach", "delete"])
@pytest.mark.parametrize("remaining", ["config", "live"])
def test_partial_detach_retries_only_remaining_reference(
    tmp_path, monkeypatch, file_objects, remaining, operation
):
    driver = _driver(tmp_path)
    calls = _no_op_systemctl(monkeypatch)
    meta = pool_base.MetaVolume(
        uuid=sys_uuid.uuid4(),
        pool=sys_uuid.uuid4(),
        project_id=sys_uuid.UUID(int=0),
        storage_location="mds://core:7776/",
        size=1,
        index=1,
    )
    volume = meta._to_dp_volume()
    volume.machine = sys_uuid.uuid4()
    file_objects(driver, volume)
    driver.create_volume(volume)
    domain, _ = _power_domain(
        driver, monkeypatch, active=True, shared=True, volume_uuid=volume.uuid
    )
    domain.UUIDString.return_value = str(volume.machine)
    domain.isPersistent.return_value = True
    xml = domain.XMLDesc.return_value
    empty = "<domain><devices/></domain>"
    state = {"live": xml, "config": xml}
    libvirt = exordos_hyper.libvirt
    domain.XMLDesc.side_effect = lambda flags=0: state[
        "config" if flags == libvirt.VIR_DOMAIN_XML_INACTIVE else "live"
    ]
    monkeypatch.setattr(
        driver, "_domains_with_xml", lambda: [(domain, ET.fromstring(state["live"]))]
    )
    live = libvirt.VIR_DOMAIN_AFFECT_LIVE
    config = libvirt.VIR_DOMAIN_AFFECT_CONFIG

    def detach(disk, flags):
        assert driver._socket_path(volume.uuid) in disk
        if flags == live | config:
            state["live" if remaining == "config" else "config"] = empty
            raise libvirt.libvirtError("partial detach")
        assert flags == (config if remaining == "config" else live)
        state[remaining] = empty

    domain.detachDeviceFlags.side_effect = detach
    pool = mock.Mock(dp_volume_map={volume.uuid: volume})
    pool.load_driver.return_value = driver
    disable = ["systemctl", "disable", "--now", driver._vhost_unit(volume.uuid)]
    meta.update_on_dp(pool)
    assert meta.status == "ERROR"
    assert meta.machine == volume.machine
    assert disable not in calls
    (observed,) = driver.list_volumes()
    assert observed.machine == volume.machine
    pool.dp_volume_map = {volume.uuid: observed}
    if operation == "delete":
        meta.delete_from_dp(pool)
        assert driver._read_remote_location(volume.uuid) is None
    else:
        meta.machine = None
        meta.update_on_dp(pool)
        assert meta.machine is None
        assert meta.status == "ACTIVE"
        assert calls.count(disable) == 1
    assert domain.detachDeviceFlags.call_count == 2
    assert disable in calls


@pytest.mark.parametrize("persistent_only", [True, False])
def test_unavailable_rawstor_target_isolated_in_pool_inventory(
    tmp_path, monkeypatch, file_objects, persistent_only
):
    driver = _driver(tmp_path, storage_pool="default-pool")
    calls = _no_op_systemctl(monkeypatch)
    owner = sys_uuid.uuid4()
    pool = pool_base.MetaPool(uuid=sys_uuid.uuid4(), driver_spec=driver._spec)
    monkeypatch.setattr(pool_base.MetaPool, "load_driver", lambda self: driver)
    machine = pool_base.Machine(
        uuid=owner, project_id=sys_uuid.UUID(int=0), cores=1, ram=512
    )
    local = pool_base.MachineVolume(
        uuid=sys_uuid.uuid4(),
        project_id=machine.project_id,
        size=1,
        storage_pool="default-pool",
    )
    healthy = pool_base.MachineVolume(
        uuid=sys_uuid.uuid4(),
        project_id=machine.project_id,
        size=3,
        storage_location="mds://healthy:7776/",
    )
    failed = pool_base.MetaVolume(
        uuid=sys_uuid.uuid4(),
        pool=pool.uuid,
        project_id=machine.project_id,
        size=5,
        storage_location="mds://offline:7776/",
    )
    for volume in (failed, healthy):
        driver._write_remote_location_drop_in(
            volume.uuid, driver._rawstor_address(volume)
        )
    target = file_objects(driver, failed)
    file_objects(driver, healthy)
    target.spec.side_effect = ConnectionRefusedError()
    domain = mock.Mock()
    domain.UUIDString.return_value = str(owner)
    domain.isPersistent.return_value = True

    def xml(disks):
        return (
            "<domain><devices>"
            + "".join(
                f'<disk type="vhostuser" device="disk"><source path="{driver._socket_path(v.uuid)}"/></disk>'
                for v in disks
            )
            + "</devices></domain>"
        )

    domain.XMLDesc.return_value = xml([failed, healthy])
    live = xml([healthy] if persistent_only else [failed, healthy])
    monkeypatch.setattr(
        driver, "_domains_with_xml", lambda: [(domain, ET.fromstring(live))]
    )
    monkeypatch.setattr(driver, "_list_machines", lambda domains: [(machine, ())])
    monkeypatch.setattr(driver, "_list_local_storage", lambda domains: ([], [local]))
    pool.restore_from_dp()
    assert pool.dp_machine_map[owner] is machine
    assert pool.dp_volume_map[local.uuid] is local
    assert pool.dp_volume_map[healthy.uuid].size == 3
    assert pool.dp_volume_map[healthy.uuid].status == "ACTIVE"
    assert pool.dp_volume_map[failed.uuid].size is None
    failed.restore_from_dp(pool)
    assert failed.status == "ERROR"
    assert failed.machine == owner
    assert failed.index == 0
    assert failed.size == 5
    failed.update_on_dp(pool)
    assert failed.status == "ERROR"
    assert not any(cmd[1] == "disable" for cmd in calls)
    target.spec.side_effect = None
    target.spec.return_value.size = 6 << 30
    pool.restore_from_dp()
    failed.restore_from_dp(pool)
    assert failed.status == "ACTIVE"
    assert failed.machine == owner
    assert failed.size == 6


def test_reconcile_vhosts_checks_systemd_and_both_domain_definitions(
    tmp_path, monkeypatch
):
    driver = _driver(tmp_path)
    calls = _no_op_systemctl(monkeypatch)
    running, enabled, live, configured, unmanaged, stopped = [
        sys_uuid.uuid4() for _ in range(6)
    ]
    for uid in (running, enabled, live, configured, stopped):
        driver._write_remote_location_drop_in(uid, "mds://core:7776/")
    calls.clear()

    def xml(uid):
        return f'<domain><devices><disk device="disk" type="vhostuser"><source path="{driver._socket_path(uid)}"/></disk></devices></domain>'

    domain = mock.Mock()
    domain.isPersistent.return_value = True
    domain.XMLDesc.return_value = xml(configured)
    monkeypatch.setattr(
        driver, "_domains_with_xml", lambda: [(domain, ET.fromstring(xml(live)))]
    )

    def systemctl(cmd, **kwargs):
        if cmd[1] == "list-units":
            output = "".join(
                f"rawstor-vhost@{uid}.service loaded active running backend\n"
                for uid in (running, live, configured, unmanaged)
            )
        elif cmd[1] == "list-unit-files":
            output = f"rawstor-vhost@{enabled}.service enabled disabled\nrawstor-vhost@.service disabled disabled\n"
        else:
            assert cmd[1] == "show"
            output = "loaded\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=output)

    monkeypatch.setattr(subprocess, "run", systemctl)
    driver._dry_run = True
    driver.reconcile_vhosts()
    assert not calls
    driver._dry_run = False
    driver.reconcile_vhosts()
    assert sorted(calls) == sorted(
        ["systemctl", "disable", "--now", driver._vhost_unit(uid)]
        for uid in (running, enabled)
    )
    assert driver._read_remote_location(running)
    assert driver._read_remote_location(enabled)
