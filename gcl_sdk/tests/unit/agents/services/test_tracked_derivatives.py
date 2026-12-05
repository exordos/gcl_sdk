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
import contextlib
import uuid
from unittest import mock

from gcl_sdk.agents.universal.dm import models as ua_models
from gcl_sdk.paas.services import builder as paas_builder


def test_paas_builder_reconciles_derivatives_on_outdated_tracked():
    instance_model = mock.Mock()
    instance_model._has_model_derivatives.return_value = True
    instance_model.get_resource_kind.return_value = "service"

    derivative_cls = mock.Mock()
    existing_target_model = mock.Mock(name="existing_target_model")
    existing_actual_model = mock.Mock(name="existing_actual_model")
    derivative_cls.from_ua_resource.side_effect = [
        existing_target_model,
        existing_actual_model,
    ]
    instance_model.derivative_model.return_value = derivative_cls

    new_derivative = mock.Mock(name="new_derivative")
    new_target_res = mock.Mock(name="new_target_res")
    new_derivative.to_ua_resource.return_value = new_target_res

    class DummyPaaSBuilder(paas_builder.PaaSBuilder):
        def actualize_paas_objects(self, instance, paas_collection):
            assert len(paas_collection.paas_objects) == 1
            pair = paas_collection.paas_objects[0]
            assert pair.target is existing_target_model
            assert pair.actual is existing_actual_model
            instance.status = "IN_PROGRESS"
            return (new_derivative,)

    svc = DummyPaaSBuilder(instance_model)
    instance = mock.Mock(uuid=uuid.uuid4(), status="ACTIVE", updated_at="ts")
    instance.get_resource_kind.return_value = "service"
    instance.get_normalized_tracked_resources.return_value = frozenset()

    target_resource = mock.Mock(uuid=instance.uuid, status="ACTIVE")
    old_deriv_target = mock.Mock(kind="deriv")
    old_deriv_actual = mock.Mock(kind="deriv")
    pair = ua_models.ResourcePair(old_deriv_target, old_deriv_actual)

    @contextlib.contextmanager
    def noop_savepoint():
        yield

    with (
        mock.patch.object(
            svc,
            "_actualize_derivative_target_resources",
            return_value=(new_target_res,),
        ) as actualize_derivs,
        mock.patch.object(svc, "post_update_instance_resource") as post_update,
        mock.patch(
            "gcl_sdk.agents.universal.services.builder.sql_utils.savepoint",
            noop_savepoint,
        ),
    ):
        svc._actualize_instance_with_outdated_tracked.__wrapped__(
            svc, instance, target_resource, [mock.Mock()], derivatives=(pair,)
        )

    actualize_derivs.assert_called_once_with(
        frozenset((new_target_res,)), frozenset((old_deriv_target,))
    )
    post_update.assert_called_once_with(instance, target_resource, (new_target_res,))
    instance.save.assert_called_once()
    assert target_resource.status == "IN_PROGRESS"
    assert target_resource.tracked_at == "ts"
    target_resource.update.assert_called_once()


def test_actualize_tracked_resources_deletes_removed_entries():
    instance_model = mock.Mock()
    svc = paas_builder.PaaSBuilder(instance_model)
    instance = mock.Mock(uuid=uuid.uuid4())
    instance.get_resource_kind.return_value = "service"

    old_ri = ua_models.RI(kind="node_set", uuid=uuid.uuid4())
    old_tracked = mock.Mock(uuid=uuid.uuid4(), target_ri=old_ri)

    svc._actualize_tracked_resources(instance, [old_tracked], frozenset())
    old_tracked.delete.assert_called_once()
