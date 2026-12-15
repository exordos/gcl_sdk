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
from __future__ import annotations

from unittest import mock
import uuid as sys_uuid

from gcl_sdk.agents.universal.dm import models
from gcl_sdk.agents.universal.services import builder


def test_actualize_tracked_resources_replaces_subscription():
    instance = mock.Mock(uuid=sys_uuid.uuid4())
    instance.get_resource_kind.return_value = "watcher"
    service = builder.UniversalBuilderService(instance_model=models.InstanceMixin)

    old_target = models.RI(kind="node_set", uuid=sys_uuid.uuid4())
    new_target = models.RI(kind="node_set", uuid=sys_uuid.uuid4())
    retained_target = models.RI(kind="node_set", uuid=sys_uuid.uuid4())
    old_subscription = mock.Mock(target_ri=old_target, uuid=sys_uuid.uuid4())
    retained_subscription = mock.Mock(target_ri=retained_target)

    with mock.patch.object(models, "PlainTrackedResource") as tracked_resource:
        service._actualize_tracked_resources(
            instance,
            (old_subscription, retained_subscription),
            frozenset({new_target, retained_target}),
        )

    tracked_resource.assert_called_once_with(
        watcher=models.RI(kind="watcher", uuid=instance.uuid).res_internal_uuid,
        watcher_kind="watcher",
        target=new_target.res_internal_uuid,
        target_kind="node_set",
    )
    tracked_resource.return_value.save.assert_called_once_with()
    old_subscription.delete.assert_called_once_with()
    retained_subscription.delete.assert_not_called()
