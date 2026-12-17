#    Copyright 2026 Genesis Corporation.
#    Licensed under the Apache License, Version 2.0 (the "License")

from types import SimpleNamespace
from unittest import mock
import uuid

from openstack.block_storage.v3 import volume
from openstack.compute.v2 import server
from openstack.network.v2 import port
import pytest

from gcl_sdk.agents.universal.drivers import cloud
from gcl_sdk.agents.universal.drivers import pool
from gcl_sdk.cloud.drivers import openstack


@pytest.mark.parametrize("count", [1, 10, 100])
def test_pool_inventory(count):
    api = mock.Mock()
    config = SimpleNamespace(connection=uuid.uuid4())
    provider = openstack.OpenStackDriver(config, connection=api)
    hypervisor = SimpleNamespace(
        uuid=uuid.uuid4(),
        driver_spec=pool.CloudPoolDriverSpec(connection=config.connection),
    )
    driver = cloud.CloudPoolDriver(hypervisor, provider=provider)
    driver.get_pool_info = mock.Mock()
    driver.list_storage_pools = mock.Mock()
    servers = []
    volumes = []
    ports = []
    project = str(uuid.uuid4())
    for i in range(count):
        identity = str(uuid.uuid4())

        def metadata(kind):
            return dict(
                pool=str(hypervisor.uuid),
                project=project,
                image="test",
                exordos=provider.marker(kind, uuid.uuid4()),
            )

        servers.append(
            server.Server(
                id=identity,
                name="vm",
                metadata=metadata("server"),
                status="ACTIVE",
                flavor={"vcpus": 2, "ram": 2048},
            )
        )
        volumes.append(
            volume.Volume(
                id=str(uuid.uuid4()),
                name="disk",
                size=5,
                status="in-use",
                attachments=[{"server_id": identity}],
                metadata=metadata("volume"),
            )
        )
        ports.append(
            port.Port(
                id=str(uuid.uuid4()),
                device_id=identity,
                mac_address=f"fa:16:3e:00:00:{i:02x}",
                description=provider.marker("port", uuid.uuid4()),
            )
        )
    api.compute.servers.return_value = servers
    api.compute.get_server.side_effect = {s.id: s for s in servers}.__getitem__
    api.network.ports.side_effect = lambda **kw: [
        p for p in ports if p.device_id == kw.get("device_id", p.device_id)
    ]
    api.block_storage.volumes.return_value = volumes
    _, _, machines, disks = driver.list_pool_resources()
    assert len(machines) == len(disks) == count
    for (vm, interfaces), disk, p in zip(machines, disks, ports, strict=True):
        assert disk.machine == vm.uuid
        assert [x.source for x in interfaces] == [p.id]
    api.compute.get_server.assert_not_called()
    api.network.ports.assert_called_once_with()
    assert len(api.method_calls) == 3


@pytest.mark.parametrize("count", [1, 10, 100])
def test_remote_pool_inventory(count):
    from gcl_sdk.agents.universal.drivers import core_pool
    from gcl_sdk.cloud.drivers import core

    config = SimpleNamespace(connection=uuid.uuid4(), project_id=uuid.uuid4())
    api = mock.Mock()
    provider = core.CoreDriver(config, client=api)
    provider.hypervisors = mock.Mock(return_value=[])
    hypervisor = pool.MachinePool(
        uuid=uuid.uuid4(),
        driver_spec=pool.CloudPoolDriverSpec(connection=config.connection),
    )
    driver = core_pool.CorePoolDriver(hypervisor, provider)
    data = {provider.path(k): [] for k in ("node", "port", "config", "volume")}
    for i in range(count):
        machine = pool.Machine(
            uuid=uuid.uuid4(),
            name="guest",
            project_id=uuid.uuid4(),
            pool=hypervisor.uuid,
            cores=1,
            ram=1024,
        )

        def row(kind, identity, **fields):
            value = dict(
                uuid=str(provider.resource_id(kind, identity)),
                project_id=provider.project,
                description=provider.marker(kind, identity),
                status="ACTIVE",
                **fields,
            )
            data[provider.path(kind)].append(value)
            return value

        node = row("node", machine.uuid, name="guest", cores=1, ram=1024)
        row("port", uuid.uuid4(), node=node["uuid"], mac=f"fa:16:3e:00:00:{i:02x}")
        disk = pool.MachineVolume(
            uuid=uuid.uuid4(),
            name="root",
            project_id=machine.project_id,
            machine=machine.uuid,
            size=8,
            index=0,
        )
        row(
            "config",
            machine.uuid,
            metadata={
                "machine": machine.dump_to_simple_view(),
                "volumes": [disk.dump_to_simple_view()],
            },
        )
        data[provider.path("volume")].append(
            dict(
                uuid=str(uuid.uuid5(uuid.UUID(node["uuid"]), "root-volume")),
                project_id=provider.project,
                node=provider.path("node") + node["uuid"],
                size=9,
                status="ACTIVE",
            )
        )
    provider.metadata = lambda c: c["metadata"]
    api.get.side_effect = lambda path, identity: next(
        r for r in data[path] if r["uuid"] == str(identity)
    )

    def page(path, **kw):
        if kw.get("page_marker"):
            return []
        return [v for v in data[path] if "node" not in kw or v["node"] == kw["node"]]

    api.filter.side_effect = page
    _, _, machines, disks = driver.list_pool_resources()
    assert len(machines) == len(disks) == count
    for (vm, interfaces), disk in zip(machines, disks, strict=True):
        assert disk.machine == vm.uuid and disk.size == 9
        assert len(interfaces) == 1
    api.get.assert_not_called()
    assert api.filter.call_count == (7 if count == 100 else 4)
