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

from unittest import mock
import uuid as sys_uuid

import pytest
from restalchemy.dm import filters as dm_filters
from restalchemy.storage import exceptions as ra_exc

from gcl_sdk.agents.universal.clients.backend import db
from gcl_sdk.agents.universal.clients.backend import exceptions as client_exc
from gcl_sdk.agents.universal.dm import models


def _make_resource(
    kind: str, uuid: sys_uuid.UUID | None = None, value: dict | None = None
) -> models.Resource:
    uuid = uuid or sys_uuid.uuid4()
    value = value or {"uuid": str(uuid), "a": 1, "b": 2}
    return models.Resource.from_value(value, kind, frozenset(value.keys()))


class TestDatabaseBackendClient:
    def test_get_success_uses_filters_and_returns_obj(self):
        # Arrange
        kind = "config"
        resource = _make_resource(kind)

        # Model and manager mocks
        obj = mock.MagicMock(name="ModelInstance")
        manager = mock.MagicMock()
        manager.get_one.return_value = obj

        model = mock.MagicMock()
        model.objects = manager

        # ModelSpec with extra filter
        ms = db.ModelSpec(
            model=model, kind=kind, filters={"project": dm_filters.EQ("p1")}
        )

        storage = mock.MagicMock()
        client = db.DatabaseBackendClient(model_specs=[ms], tf_storage=storage)
        client.set_session(object())

        # Act
        actual = client.get(resource)

        # Assert
        assert actual is obj
        # ensure filters include uuid and extra filter
        _args, kwargs = manager.get_one.call_args
        assert "filters" in kwargs
        flt = kwargs["filters"]
        assert set(flt.keys()) == {"uuid", "project"}
        assert isinstance(flt["uuid"], dm_filters.EQ)
        assert flt["uuid"].value == str(resource.uuid)
        assert isinstance(flt["project"], dm_filters.EQ)
        assert flt["project"].value == "p1"

    def test_get_maps_not_found(self):
        kind = "config"
        resource = _make_resource(kind)

        manager = mock.MagicMock()
        manager.get_one.side_effect = ra_exc.RecordNotFound(
            model="Model", filters={"uuid": str(resource.uuid)}
        )

        model = mock.MagicMock()
        model.objects = manager
        ms = db.ModelSpec(model=model, kind=kind, filters={})

        client = db.DatabaseBackendClient(model_specs=[ms], tf_storage=mock.MagicMock())
        client.set_session(object())

        with pytest.raises(client_exc.ResourceNotFound):
            client.get(resource)

    def test_list_returns_empty_if_no_filters_and_no_target_fields(self):
        kind = "config"
        # ModelSpec without predefined filters -> uses storage
        ms = db.ModelSpec(model=mock.MagicMock(), kind=kind, filters=None)

        storage = mock.MagicMock()
        storage.storage.return_value = {kind: {}}  # empty for this kind

        client = db.DatabaseBackendClient(model_specs=[ms], tf_storage=storage)
        client.set_session(object())

        res = client.list(kind)

        assert res == []
        # get_all should not be called when filters are empty
        assert not ms.model.objects.get_all.called

    def test_list_uses_storage_target_fields_to_build_in_filter(self):
        kind = "config"

        manager = mock.MagicMock()
        expected_list = [mock.MagicMock(name="Model1"), mock.MagicMock(name="Model2")]
        manager.get_all.return_value = expected_list

        model = mock.MagicMock()
        model.objects = manager

        ms = db.ModelSpec(model=model, kind=kind, filters=None)

        storage = mock.MagicMock()
        storage.storage.return_value = {
            kind: {
                "uuid1": ["a", "b"],
                "uuid2": ["a"],
            }
        }

        client = db.DatabaseBackendClient(model_specs=[ms], tf_storage=storage)
        client.set_session(object())

        res = client.list(kind)

        assert res == expected_list
        _args, kwargs = manager.get_all.call_args
        assert "filters" in kwargs and "uuid" in kwargs["filters"]
        uuid_filter = kwargs["filters"]["uuid"]
        assert isinstance(uuid_filter, dm_filters.In)
        # should include both keys from storage
        assert set(uuid_filter.value) == {"uuid1", "uuid2"}

    def test_create_injects_filter_fields_and_uses_restore_when_missing(self):
        kind = "config"
        uid = str(sys_uuid.uuid4())
        resource = _make_resource(kind, value={"uuid": uid, "a": 10})

        manager = mock.MagicMock()
        manager.get_one_or_none.return_value = None  # not exists

        model_instance = mock.MagicMock()
        model = mock.MagicMock()
        model.objects = manager
        model.restore_from_simple_view.return_value = model_instance

        # Filters should be injected into value if missing
        ms = db.ModelSpec(
            model=model,
            kind=kind,
            filters={"project": dm_filters.EQ("p1")},
            inject_filter_fields=True,
        )

        storage = mock.MagicMock()
        client = db.DatabaseBackendClient(model_specs=[ms], tf_storage=storage)
        client.set_session(object())

        actual = client.create(resource)

        # Should have called restore_from_simple_view with injected field
        kwargs = model.restore_from_simple_view.call_args.kwargs
        assert kwargs["uuid"] == uid
        assert kwargs["a"] == 10
        assert kwargs["project"] == "p1"

        # and then insert called
        model_instance.insert.assert_called_once()
        assert actual is model_instance

    def test_create_raises_already_exists(self):
        kind = "config"
        resource = _make_resource(kind)

        manager = mock.MagicMock()
        manager.get_one_or_none.return_value = mock.MagicMock()

        model = mock.MagicMock()
        model.objects = manager

        ms = db.ModelSpec(model=model, kind=kind, filters={})

        client = db.DatabaseBackendClient(model_specs=[ms], tf_storage=mock.MagicMock())
        client.set_session(object())

        with pytest.raises(client_exc.ResourceAlreadyExists):
            client.create(resource)

    def test_update_not_found_when_missing(self):
        kind = "config"
        resource = _make_resource(kind)

        manager = mock.MagicMock()
        manager.get_one_or_none.return_value = None

        model = mock.MagicMock()
        model.objects = manager

        ms = db.ModelSpec(model=model, kind=kind, filters={})
        client = db.DatabaseBackendClient(model_specs=[ms], tf_storage=mock.MagicMock())
        client.set_session(object())

        with pytest.raises(client_exc.ResourceNotFound):
            client.update(resource)

    def test_update_updates_only_non_read_only_and_calls_update(self):
        kind = "config"
        # new value wants to change both a and b
        uid = str(sys_uuid.uuid4())
        resource = _make_resource(kind, value={"uuid": uid, "a": 10, "b": 20})

        # existing object with properties and current values
        prop_a = mock.MagicMock()
        prop_a.is_read_only.return_value = True
        prop_b = mock.MagicMock()
        prop_b.is_read_only.return_value = False

        existing_obj = mock.MagicMock()
        existing_obj.properties = {"a": prop_a, "b": prop_b}
        existing_obj.a = 1
        existing_obj.b = 2
        existing_obj.is_dirty.return_value = True

        manager = mock.MagicMock()
        manager.get_one_or_none.return_value = existing_obj

        # model.from_ua_resource returns an object with desired values
        updated_obj = mock.MagicMock()
        updated_obj.a = 10
        updated_obj.b = 20

        model = mock.MagicMock()
        model.objects = manager
        model.from_ua_resource.return_value = updated_obj

        ms = db.ModelSpec(model=model, kind=kind, filters={})
        client = db.DatabaseBackendClient(model_specs=[ms], tf_storage=mock.MagicMock())
        client.set_session(object())

        actual = client.update(resource)

        # a is read-only -> unchanged
        assert existing_obj.a == 1
        # b is writable -> updated
        assert existing_obj.b == 20
        existing_obj.update.assert_called_once()
        assert actual is existing_obj

    def test_update_is_a_noop_when_nothing_changed(self):
        # The desired target carries only a read-only field, so the object
        # is left clean (is_dirty False). update() must NOT be called: a
        # no-op write still fires model side effects (e.g. a child touching
        # its parent's updated_at), which self-sustains a churn loop across
        # reconcilers sharing the row.
        kind = "config"
        uid = str(sys_uuid.uuid4())
        resource = _make_resource(kind, value={"uuid": uid, "a": 10})

        prop_a = mock.MagicMock()
        prop_a.is_read_only.return_value = True

        existing_obj = mock.MagicMock()
        existing_obj.properties = {"a": prop_a}
        existing_obj.a = 1
        existing_obj.is_dirty.return_value = False

        manager = mock.MagicMock()
        manager.get_one_or_none.return_value = existing_obj

        model = mock.MagicMock()
        model.objects = manager
        model.from_ua_resource.return_value = mock.MagicMock(a=10)

        ms = db.ModelSpec(model=model, kind=kind, filters={})
        client = db.DatabaseBackendClient(model_specs=[ms], tf_storage=mock.MagicMock())
        client.set_session(object())

        actual = client.update(resource)

        # read-only field left untouched, and no write issued
        assert existing_obj.a == 1
        existing_obj.update.assert_not_called()
        assert actual is existing_obj

    def test_delete_deletes_when_found_and_noop_when_missing(self):
        kind = "config"
        resource = _make_resource(kind)

        # Case 1: found and deleted
        obj = mock.MagicMock()
        manager = mock.MagicMock()
        manager.get_one.return_value = obj

        model = mock.MagicMock()
        model.objects = manager
        ms = db.ModelSpec(model=model, kind=kind, filters={})

        client = db.DatabaseBackendClient(model_specs=[ms], tf_storage=mock.MagicMock())
        client.set_session(object())
        client.delete(resource)
        obj.delete.assert_called_once()

        # Case 2: not found -> should not raise
        manager.get_one.side_effect = ra_exc.RecordNotFound(
            model="Model", filters={"uuid": str(resource.uuid)}
        )
        client.delete(resource)
        # No exception raised


@pytest.mark.parametrize("method", ["get", "list", "create", "update"])
def test_projection_runs_in_the_read_or_write_session(method):
    obj = mock.MagicMock()
    obj.is_dirty.return_value = False
    model = mock.MagicMock()
    model.objects.get_one.return_value = obj
    model.objects.get_all.return_value = [obj]
    model.objects.get_one_or_none.return_value = None if method == "create" else obj
    model.from_ua_resource.return_value = obj
    session = object()
    calls = []

    def project(rows, session=None):
        calls.append((rows, session))
        for row in rows:
            row.observed = "ready"

    model.project_observations = project
    spec = db.ModelSpec(model, "node", filters={})
    client = db.DatabaseBackendClient([spec], mock.MagicMock(), session=session)
    if method == "list":
        # An explicit nonempty filter enables listing.
        spec = spec._replace(filters={"project_id": dm_filters.EQ("p1")})
        client = db.DatabaseBackendClient([spec], mock.MagicMock(), session=session)
        result = client.list("node")
        assert result == [obj]
    else:
        result = getattr(client, method)(_make_resource("node"))
        assert result is obj
    assert calls == [([obj], session)]
    assert obj.observed == "ready"


def test_collection_specs_pick_up_the_models_explicit_projector():
    class Model:
        @classmethod
        def project_observations(cls, rows, session=None):
            return rows

    (spec,) = db.ModelSpec.from_collection([(Model, "node")], {})
    assert len(spec) == 4
    db.DatabaseBackendClient._project(spec, [], None)
