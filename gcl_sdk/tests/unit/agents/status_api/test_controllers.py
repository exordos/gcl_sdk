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

import pytest
from restalchemy.api import constants as ra_c
from restalchemy.api import contexts
from restalchemy.dm import filters as dm_filters
from restalchemy.storage.sql import orm
from webob import request

from gcl_sdk.agents.universal import constants as c
from gcl_sdk.agents.universal.api import controllers as sdk_controllers
from gcl_sdk.agents.universal.api import crypto
from gcl_sdk.agents.universal.api import packers
from gcl_sdk.agents.universal.status_api import controllers
from gcl_sdk.agents.universal.status_api.dm import models as status_models


def _req_for_method(method):
    req = request.Request(environ={})
    req.api_context = contexts.RequestContext(req)
    req.api_context.set_active_method(method)
    return req


class TestUniversalAgentsControllerFieldPermissions:
    def test_status_is_read_only_for_update_only(self):
        # CREATE stays RW: older clients that still send their own initial
        # status (e.g. exordos_seed) must not get their request rejected -
        # the controller overrides the value instead (see
        # TestUniversalAgentsControllerCreate).
        perms = controllers.UniversalAgentsController.__resource__._fields_permissions

        assert perms.is_readonly("status", _req_for_method(ra_c.CREATE)) is False
        assert perms.is_readonly("status", _req_for_method(ra_c.UPDATE)) is True


class TestUniversalAgentsControllerCreate:
    def test_create_always_starts_the_agent_active(self):
        # A client-supplied status (e.g. from an older client that still
        # sends one) must not be rejected - it's simply overridden, same
        # end result as on update.
        controller = controllers.UniversalAgentsController(mock.MagicMock())

        with mock.patch.object(status_models.UniversalAgent, "insert"):
            result = controller.create(
                uuid=sys_uuid.uuid4(),
                name="agent",
                node=sys_uuid.uuid4(),
                status=c.AgentStatus.DISABLED.value,
            )

        assert result.status == c.AgentStatus.ACTIVE.value


class TestUniversalAgentsControllerUpdate:
    def test_update_always_activates_the_agent(self):
        # A re-registering agent (e.g. after its capabilities changed) goes
        # through this path - it must always end up ACTIVE, regardless of
        # what status it was in before or what the client sends, since
        # `status` is read-only over the API (see the controller's
        # fields_permissions) even though the underlying model field itself
        # stays freely writable for other in-process code (builders, etc).
        controller = controllers.UniversalAgentsController(mock.MagicMock())
        agent = mock.MagicMock()
        uuid = sys_uuid.uuid4()

        with mock.patch.object(controller, "get", return_value=agent) as mock_get:
            result = controller.update(uuid, name="new-name")

        mock_get.assert_called_once_with(uuid=uuid)
        agent.update_dm.assert_called_once_with(
            values={"name": "new-name", "status": c.AgentStatus.ACTIVE.value}
        )
        agent.update.assert_called_once_with()
        assert result is agent


def _encrypted_request(
    node_uuid, *, method="GET", key=None, body=None, content_type=None
):
    key = key or crypto.generate_key()
    nonce = crypto.generate_nonce()
    req = mock.MagicMock()
    req.method = method
    req.content_type = (
        content_type
        if content_type is not None
        else packers.ENCRYPTED_JSON_CONTENT_TYPE
    )
    req.body = (
        body
        if body is not None
        else crypto.encrypt_chacha20_poly1305(key, b"null", nonce)
    )
    info = mock.MagicMock(spec=packers.EncryptionInformation)
    info.node_uuid = node_uuid
    info.encryption_key = key
    info.request_nonce = nonce
    info.is_requires_encryption.return_value = True
    req.context.encryption_information = info
    return req


class TestStatusApiNodeAccess:
    def test_agent_create_and_update_reject_foreign_node(self):
        node_uuid = sys_uuid.uuid4()
        other_node = sys_uuid.uuid4()
        controller = controllers.UniversalAgentsController(
            _encrypted_request(node_uuid, method="POST")
        )

        with pytest.raises(sdk_controllers.AgentAccessDenied):
            controller.create(
                uuid=sys_uuid.uuid4(),
                name="agent",
                node=other_node,
            )

        with pytest.raises(sdk_controllers.AgentAccessDenied):
            controller.update(sys_uuid.uuid4(), node=other_node)

    def test_agent_and_resource_update_without_node_reject_foreign_owner(self):
        node_uuid = sys_uuid.uuid4()
        other_node = sys_uuid.uuid4()

        foreign_agent = mock.MagicMock(node=other_node)
        agent_ctrl = controllers.UniversalAgentsController(
            _encrypted_request(node_uuid, method="PUT")
        )
        with (
            mock.patch.object(
                sdk_controllers.BaseSdkResourceController,
                "get",
                return_value=foreign_agent,
            ),
            pytest.raises(sdk_controllers.AgentAccessDenied),
        ):
            agent_ctrl.update(sys_uuid.uuid4(), name="hijack")
        foreign_agent.update_dm.assert_not_called()

        foreign_resource = mock.MagicMock(node=other_node)
        parent = mock.MagicMock(kind="service")
        res_ctrl = controllers.ResourcesController(
            _encrypted_request(node_uuid, method="PUT")
        )
        with (
            mock.patch.object(
                orm.ObjectCollection, "get_one", return_value=foreign_resource
            ),
            pytest.raises(sdk_controllers.AgentAccessDenied),
        ):
            res_ctrl.update(parent, sys_uuid.uuid4(), status="ACTIVE")
        foreign_resource.update_dm.assert_not_called()

    def test_resources_create_defaults_missing_node_to_request_node(self):
        node_uuid = sys_uuid.uuid4()
        parent = mock.MagicMock(kind="service")
        controller = controllers.ResourcesController(
            _encrypted_request(node_uuid, method="POST")
        )

        with mock.patch.object(
            sdk_controllers.BaseSdkNestedResourceController,
            "create",
            return_value="created",
        ) as mock_create:
            assert controller.create(parent, uuid=sys_uuid.uuid4()) == "created"

        assert mock_create.call_args.kwargs["node"] == node_uuid

    def test_agent_delete_verifies_encrypted_body_and_returns_agent(self):
        node_uuid = sys_uuid.uuid4()
        agent = mock.MagicMock(node=node_uuid)
        bad_req = _encrypted_request(node_uuid, method="DELETE", body=b"invalid")
        bad_controller = controllers.UniversalAgentsController(bad_req)

        with pytest.raises(sdk_controllers.AgentAccessDenied):
            bad_controller.delete(sys_uuid.uuid4())

        req = _encrypted_request(node_uuid, method="DELETE")
        controller = controllers.UniversalAgentsController(req)
        with mock.patch.object(
            sdk_controllers.BaseSdkResourceController, "get", return_value=agent
        ):
            result = controller.delete(sys_uuid.uuid4())

        agent.delete.assert_called_once_with()
        assert result is agent

    def test_resources_filter_scopes_to_request_node(self):
        node_uuid = sys_uuid.uuid4()
        parent = mock.MagicMock(kind="service")
        controller = controllers.ResourcesController(_encrypted_request(node_uuid))

        with mock.patch.object(
            orm.ObjectCollection, "get_all", return_value=[]
        ) as mock_get_all:
            controller.filter(parent, filters={})

        mock_get_all.assert_called_once_with(
            filters={
                "kind": dm_filters.EQ("service"),
                "node": dm_filters.EQ(str(node_uuid)),
            }
        )

    def test_resources_create_checks_node_kind_and_target(self):
        node_uuid = sys_uuid.uuid4()
        other_node = sys_uuid.uuid4()
        parent = mock.MagicMock(kind="service")
        controller = controllers.ResourcesController(
            _encrypted_request(node_uuid, method="POST")
        )

        with pytest.raises(sdk_controllers.AgentAccessDenied):
            controller.create(parent, node=other_node)

        with pytest.raises(sdk_controllers.AgentAccessDenied):
            controller.create(parent, node=node_uuid, kind=mock.MagicMock(kind="other"))

        mismatched_target = mock.MagicMock(uuid=sys_uuid.uuid4(), kind="service")
        with (
            mock.patch.object(
                orm.ObjectCollection,
                "get_one_or_none",
                return_value=mismatched_target,
            ),
            pytest.raises(sdk_controllers.AgentAccessDenied),
        ):
            controller.create(
                parent,
                uuid=sys_uuid.uuid4(),
                res_uuid=sys_uuid.uuid4(),
                node=node_uuid,
            )

    def test_resources_get_and_delete_verify_encryption_and_ownership(self):
        node_uuid = sys_uuid.uuid4()
        other_node = sys_uuid.uuid4()
        parent = mock.MagicMock(kind="service")

        bad_controller = controllers.ResourcesController(
            _encrypted_request(node_uuid, method="GET", body=b"tampered")
        )
        with pytest.raises(sdk_controllers.AgentAccessDenied):
            bad_controller.get(sys_uuid.uuid4(), parent)

        foreign_resource = mock.MagicMock(node=other_node)
        controller = controllers.ResourcesController(
            _encrypted_request(node_uuid, method="GET")
        )
        with (
            mock.patch.object(
                orm.ObjectCollection, "get_one", return_value=foreign_resource
            ),
            pytest.raises(sdk_controllers.AgentAccessDenied),
        ):
            controller.get(sys_uuid.uuid4(), parent)

        own_resource = mock.MagicMock(node=node_uuid)
        del_controller = controllers.ResourcesController(
            _encrypted_request(node_uuid, method="DELETE")
        )
        with mock.patch.object(
            orm.ObjectCollection, "get_one", return_value=own_resource
        ):
            result = del_controller.delete(parent, sys_uuid.uuid4())

        own_resource.delete.assert_called_once_with()
        assert result is own_resource
