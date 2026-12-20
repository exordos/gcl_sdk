#    Copyright 2026 Genesis Corporation.
#    Licensed under the Apache License, Version 2.0 (the "License")

import types
from unittest import mock
import uuid

from openstack.block_storage.v3 import volume
from openstack.compute.v2 import server
from openstack.network.v2 import port
import pytest

from gcl_sdk.agents.universal.drivers import cloud
from gcl_sdk.agents.universal.drivers import pool
from gcl_sdk.cloud.drivers import openstack


def inventory_pool(count=3):
    api = mock.Mock()
    config = types.SimpleNamespace(connection=uuid.uuid4())
    provider = openstack.OpenStackDriver(config, connection=api)
    hypervisor = types.SimpleNamespace(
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
    api.network.ports.return_value = ports
    api.block_storage.volumes.return_value = volumes
    api.block_storage.get_volume.side_effect = {v.id: v for v in volumes}.__getitem__
    machine = types.SimpleNamespace(uuid=provider.identity(servers[0], "server"))
    return driver, machine, servers, volumes


@pytest.mark.parametrize("count", [1, 10, 100])
def test_pool_inventory(count):
    driver, _, _, _ = inventory_pool(count)
    api = driver.cloud.api
    ports = api.network.ports.return_value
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

    config = types.SimpleNamespace(connection=uuid.uuid4(), project_id=uuid.uuid4())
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


def test_group_create_timeout_does_not_duplicate_the_group():
    api = mock.Mock()
    provider = openstack.OpenStackDriver(
        types.SimpleNamespace(connection=uuid.uuid4()), connection=api
    )
    network, group = uuid.uuid4(), uuid.uuid4()
    groups = []
    api.network.security_groups.side_effect = lambda: list(groups)

    def create(**kwargs):
        groups.append(dict(id=str(uuid.uuid4()), **kwargs))
        raise TimeoutError

    api.network.create_security_group.side_effect = create
    index = provider.security_group_index(network)
    with pytest.raises(TimeoutError):
        provider.ensure_security_group(group, network=network, index=index)
    with pytest.raises(RuntimeError, match="uncertain"):
        provider.ensure_security_group(group, network=network, index=index)
    assert provider.ensure_security_group(group, network=network) == groups[0]
    api.network.create_security_group.assert_called_once()


@pytest.mark.parametrize("kind", ["server", "volume"])
def test_inventory_refuses_duplicate_marker(kind):
    driver, _, servers, disks = inventory_pool()
    objects = servers if kind == "server" else disks
    objects[-1].metadata["exordos"] = objects[0].metadata["exordos"]
    with pytest.raises(RuntimeError, match=f"Duplicate managed {kind} identity"):
        driver.list_pool_resources()


def test_machine_disk_lookup_skips_unrelated_attachments():
    driver, machine, _, disks = inventory_pool(100)
    found = driver.list_volumes(machine)
    assert [v.uuid for v in found] == [driver.cloud.identity(disks[0], "volume")]
    driver.cloud.api.compute.get_server.assert_not_called()


@pytest.mark.parametrize(
    "changed", [None, "server", "volume", "pool", "marker", "attachment"]
)
def test_machine_delete_rechecks_only_selected_resources(changed):
    driver, machine, servers, disks = inventory_pool()
    api = driver.cloud.api
    target = servers[0]
    disks[1].attachments = [{"server_id": target.id}]

    def mark(identifier, **metadata):
        disk = next(d for d in disks if d.id == identifier)
        disk.metadata.update(metadata)
        if changed == "server":
            target.metadata["exordos"] = "foreign"

    def remove(identifier, **kwargs):
        assert identifier == target.id
        for disk in disks[:2]:
            disk.attachments = []
        if changed == "volume":
            disks[0].metadata["exordos"] = driver.cloud.marker("volume", uuid.uuid4())
        if changed == "pool":
            disks[0].metadata["pool"] = str(uuid.uuid4())
        if changed == "marker":
            disks[0].metadata.pop("deleting_machine")
        if changed == "attachment":
            disks[0].attachments = [{"server_id": servers[2].id}]

    api.block_storage.set_volume_metadata.side_effect = mark
    api.compute.delete_server.side_effect = remove
    if changed:
        with pytest.raises(
            ValueError, match="identity mismatch|marker mismatch|Detach volume"
        ):
            driver.delete_machine(machine)
        if changed == "server":
            api.compute.delete_server.assert_not_called()
        api.block_storage.delete_volume.assert_not_called()
    else:
        driver.delete_machine(machine)
        assert api.block_storage.delete_volume.call_args_list == [
            mock.call(v.id, ignore_missing=True) for v in disks[:2]
        ]
    api.compute.get_server.assert_called_once_with(target.id)
    api.compute.servers.assert_called_once_with(details=True)
    api.block_storage.volumes.assert_called_once_with(details=True)
    assert api.block_storage.set_volume_metadata.call_count == 2
    assert api.block_storage.get_volume.call_args_list == [
        mock.call(v.id)
        for v in disks[: 0 if changed == "server" else 1 if changed else 2]
    ]


def test_neutron_inventory_is_scoped_and_invalidated_before_writes():
    driver = openstack.OpenStackDriver(
        types.SimpleNamespace(connection=uuid.uuid4()), connection=mock.Mock()
    )
    api = driver.api.network
    net_id, router_id = uuid.uuid4(), uuid.uuid4()
    network = mock.Mock(id="net", get={"description": driver.marker("network", net_id)}.get)
    router = mock.Mock(id="router", get={"description": driver.marker("router", router_id)}.get)
    api.networks.return_value = [network]
    api.routers.return_value = [router]
    api.ports.return_value = [mock.Mock(fixed_ips=[{"subnet_id": str(i)} for i in range(100)])]
    for iteration in (1, 2):
        with openstack.network_inventory():
            for i in range(100):
                subnet = mock.Mock(
                    id=str(i), get={"description": driver.marker("subnet", uuid.uuid4())}.get
                )
                assert driver.ensure_network(net_id, "net") is network
                assert driver.ensure_router(router_id, subnet) is router
            assert api.networks.call_count == api.routers.call_count == iteration
            assert api.ports.call_count == iteration
            api.add_interface_to_router.assert_not_called()
    with openstack.network_inventory():
        assert driver.network(net_id) is network
        api.delete_network.side_effect = TimeoutError
        with pytest.raises(TimeoutError):
            driver.delete_network(network)
        api.networks.return_value = []
        assert driver.network(net_id) is None


def test_gateway_server_inventory_is_fresh_after_deletion():
    api = mock.Mock()
    driver = openstack.OpenStackDriver(types.SimpleNamespace(connection=uuid.uuid4()), api)
    pool_id, endpoint = uuid.uuid4(), uuid.uuid4()
    gateway = server.Server(
        id=str(uuid.uuid4()),
        metadata={"pool": str(pool_id), "exordos": driver.marker("server", endpoint)},
    )
    api.compute.servers.side_effect = [[gateway], []]
    with openstack.network_inventory():
        assert driver.server(endpoint, pool_id) is gateway
        assert driver.server(uuid.uuid4(), pool_id) is None
        api.compute.servers.assert_called_once_with(details=True)
        driver.delete_server(gateway)
        assert driver.server(endpoint, pool_id) is None
    assert api.compute.servers.call_count == 2


@pytest.mark.parametrize("status, task", [("DELETED", None), ("ACTIVE", "deleting")])
def test_server_deletion_in_progress_is_not_resubmitted(status, task):
    api = mock.Mock()
    driver = openstack.OpenStackDriver(types.SimpleNamespace(connection=uuid.uuid4()), api)
    gateway = server.Server(
        id=str(uuid.uuid4()),
        metadata={"exordos": driver.marker("server", uuid.uuid4())},
        status=status,
        task_state=task,
    )
    driver.delete_server(gateway)
    api.compute.delete_server.assert_not_called()
    if task == "deleting":
        api.compute.wait_for_delete.assert_called_once_with(gateway, wait=180)
    else:
        api.compute.wait_for_delete.assert_not_called()
