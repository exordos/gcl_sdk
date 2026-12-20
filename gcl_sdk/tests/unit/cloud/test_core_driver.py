# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0

import dataclasses
import json
from unittest import mock
import uuid

from bazooka import exceptions
import pytest

from gcl_sdk.agents.universal.drivers import core_pool
from gcl_sdk.agents.universal.drivers import pool
from gcl_sdk.cloud import bootstrap
from gcl_sdk.cloud.drivers import core


@pytest.fixture
def driver():
    config = core.CoreConfig(
        uuid.uuid4(),
        "https://core.example",
        uuid.uuid4(),
        (uuid.uuid4(),),
        {"username": "operator", "password": "secret"},
    )
    return core.CoreDriver(config, client=mock.Mock())


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "http://u:p@core/",
        "https://core/?token=secret",
        "https://core/#fragment",
    ],
)
def test_configuration_rejects_credential_and_non_http_urls(driver, url):
    with pytest.raises(ValueError, match="Core API URL"):
        dataclasses.replace(driver.config, api_url=url)


def test_configuration_does_not_expose_auth_in_repr(driver):
    assert "secret" not in repr(driver.config)


def test_get_does_not_adopt_foreign_resource(driver):
    identity = uuid.uuid4()
    driver.client.get.return_value = {
        "uuid": str(driver.resource_id("node", identity)),
        "project_id": str(uuid.uuid4()),
        "description": driver.marker("node", identity),
    }
    with pytest.raises(ValueError, match="ownership"):
        driver.delete("node", identity)
    driver.client.delete.assert_not_called()


def test_matching_marker_does_not_adopt_wrong_uuid(driver):
    identity = uuid.uuid4()
    value = {
        "uuid": str(uuid.uuid4()),
        "project_id": driver.project,
        "description": driver.marker("node", identity),
    }
    assert driver.identity("node", value) is None


def test_ensure_retries_conflicting_create_without_duplicates(driver):
    identity = uuid.uuid4()
    value = {
        "uuid": str(driver.resource_id("node", identity)),
        "project_id": driver.project,
        "description": driver.marker("node", identity),
    }
    driver.client.get.side_effect = [exceptions.NotFoundError(mock.Mock()), value]
    driver.client.create.side_effect = exceptions.ConflictError(mock.Mock())
    assert driver.ensure("node", identity, name="workload") == value
    driver.client.create.assert_called_once()


def test_list_collects_all_pages_and_filters_unmanaged_rows(driver):
    values = []
    for _ in range(101):
        identity = uuid.uuid4()
        values.append(
            {
                "uuid": str(driver.resource_id("node", identity)),
                "project_id": driver.project,
                "description": driver.marker("node", identity),
            }
        )
    driver.client.filter.side_effect = [values[:100], values[100:]]
    assert driver.list("node") == values
    assert driver.client.filter.call_args.kwargs["page_marker"] == values[99]["uuid"]
    assert driver.client.filter.call_args.kwargs["project_id"] == driver.project


def test_api_error_is_not_interpreted_as_empty_inventory(driver):
    driver.client.filter.side_effect = exceptions.UnauthorizedError(mock.Mock())
    with pytest.raises(exceptions.UnauthorizedError):
        driver.list("node")


def test_update_does_not_write_when_already_converged(driver):
    identity = uuid.uuid4()
    driver.client.get.return_value = {
        "uuid": str(driver.resource_id("node", identity)),
        "project_id": driver.project,
        "description": driver.marker("node", identity),
        "name": "workload",
    }
    driver.update("node", identity, name="workload")
    driver.client.update.assert_not_called()


def test_bootstrap_preserves_provider_identity_and_agent(driver):
    machine = pool.Machine(
        project_id=uuid.uuid4(),
        uuid=uuid.uuid4(),
        name="workload",
        cores=1,
        ram=1024,
        image="https://images.example/os.raw.zst",
    )
    data = bootstrap.agent_user_data(
        uuid.uuid4(),
        "private-key",
        "https://orch.example",
        "https://status.example",
        "gcl_sdk==3.7.3",
    )
    script = core_pool.bootstrap_script(driver.config.connection, machine, [], data)
    compile(script, "bootstrap", "exec")
    assert "systemctl disable" not in script
    assert "BindReadOnlyPaths=" in script
    assert "BindPaths=" in script
    assert "exordos-universal-agent.service" not in script
    config = {"body": {"content": script}}
    metadata = driver.metadata(config)
    assert "user_data" not in metadata["machine"]
    assert (
        json.loads(script.splitlines()[0].removeprefix("# exordos-provider "))
        == metadata
    )


def test_disk_is_pending_until_remote_node_materializes_it(driver):
    remote = mock.Mock()
    remote.get.return_value = None
    adapter = core_pool.CorePoolDriver(mock.Mock(), remote)
    volume = pool.MachineVolume(
        project_id=uuid.uuid4(),
        uuid=uuid.uuid4(),
        name="root",
        machine=uuid.uuid4(),
        size=10,
    )
    pending = adapter.create_volume(volume)
    assert pending.status == "IN_PROGRESS"
    remote.ensure.assert_not_called()


def test_unattached_disk_is_rejected_before_mutation(driver):
    remote = mock.Mock()
    adapter = core_pool.CorePoolDriver(mock.Mock(), remote)
    with pytest.raises(ValueError, match="belong"):
        adapter.create_volume(
            pool.MachineVolume(
                project_id=uuid.uuid4(), uuid=uuid.uuid4(), name="disk", size=10
            )
        )
    remote.ensure.assert_not_called()


def test_reserved_port_and_empty_data_disk_can_create_node(driver):
    remote = mock.Mock()
    remote.config.connection = driver.config.connection
    remote.project = driver.project
    remote.client.get.return_value = {
        "uuid": str(uuid.uuid4()),
        "project_id": driver.project,
        "network": str(uuid.uuid4()),
    }
    remote.get.return_value = {
        "uuid": str(uuid.uuid4()),
        "subnet": str(uuid.uuid4()),
        "status": "NEW",
        "ipv4": "10.10.0.2",
        "mac": "52:54:00:00:00:01",
    }
    owner = uuid.uuid4()
    machine = pool.Machine(
        uuid=uuid.uuid4(),
        project_id=owner,
        name="workload",
        cores=1,
        ram=1024,
        user_data=bootstrap.agent_user_data(
            uuid.uuid4(),
            "private-key",
            "https://orch.example",
            "https://status.example",
            "gcl_sdk==3.7.3",
        ),
    )
    disks = [
        pool.MachineVolume(
            uuid=uuid.uuid4(),
            project_id=owner,
            name="disk",
            machine=machine.uuid,
            size=8,
            index=index,
            image="https://images.example/os.raw.zst" if index == 0 else None,
        )
        for index in (0, 1)
    ]
    port = pool.Port(uuid=uuid.uuid4(), project_id=owner, mac="52:54:00:00:00:01")
    adapter = core_pool.CorePoolDriver(mock.Mock(uuid=uuid.uuid4()), remote)
    adapter._machine = mock.Mock(return_value=mock.sentinel.created)
    assert adapter.create_machine(machine, disks, [port]) is mock.sentinel.created
    fields = remote.ensure.call_args.kwargs
    assert "image" not in fields["disk_spec"]["disks"][1]
    assert "private-key" in fields["bootstrap"]["content"]
    assert fields["ports"] == [remote.get.return_value["uuid"]]


def test_storage_inventory_describes_classes_not_physical_pool_pinning(driver):
    remote = mock.Mock()
    remote.resource_id.side_effect = driver.resource_id
    remote.hypervisors.return_value = [
        {
            "storage_pools": [
                {
                    "uuid": str(uuid.uuid4()),
                    "tier": "WARM",
                    "ephemeral": False,
                    "capacity_usable": size,
                    "capacity_provisioned": 2,
                    "available_actual": size - 2,
                }
                for size in (10, 20)
            ]
        }
    ]
    values = core_pool.CorePoolDriver(mock.Mock(), remote).list_storage_pools()
    assert len(values) == 1
    assert values[0].name == "core:WARM:durable"
    assert values[0].capacity_usable == 30
    assert values[0].available_actual == 18
    assert values[0].capacity_provisioned == 4


def test_vm_resize_updates_cpu_and_memory_together(driver):
    remote = mock.Mock()
    machine = mock.Mock(uuid=uuid.uuid4())
    core_pool.CorePoolDriver(mock.Mock(), remote).resize_machine(machine, 2, 2048)
    remote.update.assert_called_once_with("node", machine.uuid, cores=2, ram=2048)


def test_provider_http_logging_redacts_password_bootstrap_and_tokens(driver, caplog):
    import logging

    import requests

    provider = core.CoreDriver(driver.config)
    http = provider.client._http_client
    assert provider.client._auth._http_client is http
    session = http.SESSION(auth=None, verify_ssl=True)
    response = requests.Response()
    response.status_code = 200
    response.url = (
        "https://core.example/v1/iam/clients/default/actions/get_token/invoke"
    )
    response._content = b'{"access_token":"private-token-sentinel"}'
    response.headers["Content-Type"] = "application/json"
    with caplog.at_level(logging.INFO, logger="bazooka.client"):
        session.prepare_request(
            requests.Request(
                "POST",
                response.url,
                json={
                    "password": "private-password-sentinel",
                    "bootstrap": "private-bootstrap-sentinel",
                },
            )
        )
        session._log_response(response)
    assert "private-password-sentinel" not in caplog.text
    assert "private-bootstrap-sentinel" not in caplog.text
    assert "private-token-sentinel" not in caplog.text
    assert "SENSITIVE_DATA" in caplog.text


@pytest.mark.parametrize("power", ["ON", "OFF"])
def test_inventory_reads_live_power_and_fetches_each_config_once(driver, power):
    spec = pool.CloudPoolDriverSpec(connection=driver.config.connection)
    hypervisor = pool.MachinePool(uuid=uuid.uuid4(), driver_spec=spec)
    machine = pool.Machine(
        uuid=uuid.uuid4(),
        project_id=uuid.uuid4(),
        pool=hypervisor.uuid,
        name="guest",
        cores=1,
        ram=1024,
    )
    node = dict(machine.dump_to_simple_view(), power_state=power, status="ACTIVE")
    node.update(
        uuid=str(driver.resource_id("node", machine.uuid)),
        project_id=driver.project,
        description=driver.marker("node", machine.uuid),
    )
    driver.hypervisors = mock.Mock(return_value=[])
    config = {
        "uuid": str(driver.resource_id("config", machine.uuid)),
        "project_id": driver.project,
        "description": driver.marker("config", machine.uuid),
        "status": "ACTIVE",
    }
    driver.list = mock.Mock(
        side_effect=lambda kind, **kw: {"node": [node], "config": [config]}.get(kind, [])
    )
    driver.get = mock.Mock()
    driver.metadata = mock.Mock(
        return_value={
            "machine": machine.dump_to_simple_view(),
            "volumes": [],
        }
    )
    driver.client.filter.return_value = []
    adapter = core_pool.CorePoolDriver(hypervisor, driver)
    _, _, machines, _ = adapter.list_pool_resources()
    assert machines[0][0].power_state == power
    driver.hypervisors.assert_called_once()
    assert driver.list.call_args_list.count(mock.call("node")) == 1
    assert driver.list.call_args_list.count(mock.call("config", name="provider-bootstrap")) == 1
    driver.get.assert_not_called()


def test_power_actions_use_the_owned_remote_node(driver):
    machine = mock.Mock(uuid=uuid.uuid4())
    remote_id = driver.resource_id("node", machine.uuid)
    driver.client.get.return_value = {
        "uuid": str(remote_id),
        "project_id": driver.project,
        "description": driver.marker("node", machine.uuid),
    }
    adapter = core_pool.CorePoolDriver(mock.Mock(), driver)
    adapter.shutdown_machine(machine)
    adapter.start_machine(machine)
    adapter.reset_machine(machine)
    assert driver.client.do_action.call_args_list == [
        mock.call(driver.path("node"), name, remote_id, invoke=True)
        for name in ("power_off", "power_on", "reboot")
    ]


@pytest.mark.parametrize("index", [1, 2, 4096])
def test_add_disk_to_existing_node_survives_retry_and_inventory_refresh(driver, index):
    machine, project, identity = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    hypervisor = pool.MachinePool(
        uuid=uuid.uuid4(),
        driver_spec=pool.CloudPoolDriverSpec(connection=driver.config.connection),
    )
    root = {"size": 50, "label": "root", "image": "base"}
    node = {
        "uuid": str(driver.resource_id("node", machine)),
        "project_id": driver.project,
        "description": driver.marker("node", machine),
        "disk_spec": {"kind": "disks", "disks": [root]},
    }
    metadata = {
        "machine": {
            "uuid": str(machine),
            "project_id": str(project),
            "pool": str(hypervisor.uuid),
        },
        "volumes": [],
    }
    driver.list = mock.Mock(return_value=[node])
    driver.client.get.return_value = node
    driver.client.filter.return_value = []

    def update(path, ref, **fields):
        assert ref == uuid.UUID(node["uuid"])
        node.update(fields)
        if driver.client.update.call_count == 1:
            raise TimeoutError

    driver.client.update.side_effect = update
    adapter = core_pool.CorePoolDriver(hypervisor, driver)
    adapter._bootstrap = mock.Mock(return_value=("ACTIVE", metadata))
    volume = pool.MetaVolume(
        uuid=identity,
        pool=hypervisor.uuid,
        machine=machine,
        name=str(identity),
        project_id=project,
        size=100,
        index=index,
        ephemeral=False,
        label="data",
    )
    storage = adapter._storage_pools(
        [
            {
                "storage_pools": [
                    {
                        "capacity_usable": 1000,
                        "available_actual": 1000,
                        "capacity_provisioned": 0,
                        "ephemeral": False,
                    }
                ]
            }
        ]
    )
    runtime = mock.Mock(
        dp_volume_map={}, dp_machine_map={machine: node}, storage_pools=storage
    )
    runtime.load_driver.return_value = adapter
    with pytest.raises(TimeoutError):
        volume.dump_to_dp(runtime)
    volume.dump_to_dp(runtime)
    assert volume.status == "IN_PROGRESS"
    label = node["disk_spec"]["disks"][1]["label"]
    assert node["disk_spec"]["disks"] == [
        root,
        {"label": label, "size": 100, "tier": "WARM", "ephemeral": False},
    ]
    assert adapter.list_volumes() == []
    volume.dump_to_dp(runtime)
    driver.client.update.assert_called_once()
    driver.client.filter.return_value = [
        {
            "uuid": str(uuid.uuid5(uuid.UUID(node["uuid"]), label)),
            "size": 100,
            "status": "ACTIVE",
        }
    ]
    # A provider-local disk must not be adopted as an upper Core volume.
    node["disk_spec"]["disks"].append({"label": "exordos-local", "size": 20})
    driver.client.filter.return_value.append(
        {
            "uuid": str(uuid.uuid5(uuid.UUID(node["uuid"]), "exordos-local")),
            "size": 20,
            "status": "ACTIVE",
        }
    )
    (observed,) = adapter.list_volumes()
    assert observed.uuid == identity
    assert observed.machine == machine
    assert observed.project_id == project
    assert observed.index == index
    assert observed.storage_pool == "core:WARM:durable"
    runtime.dp_volume_map = {identity: observed}
    volume.restore_from_dp(runtime)
    assert volume.status == "ACTIVE"
    observed.size = 120
    adapter.resize_volume(observed)
    assert node["disk_spec"]["disks"][1]["size"] == 120
    assert node["disk_spec"]["disks"][0] == root
