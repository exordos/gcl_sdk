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
import uuid as sys_uuid

from restalchemy.api import actions
from restalchemy.api import constants as ra_c
from restalchemy.api import field_permissions as field_p
from restalchemy.api import resources
from restalchemy.dm import filters as dm_filters

from gcl_sdk.agents.universal import constants as c
from gcl_sdk.agents.universal.api import controllers as sdk_controllers
from gcl_sdk.agents.universal.api import crypto
from gcl_sdk.agents.universal.dm import models as ua_models
from gcl_sdk.agents.universal.status_api.dm import models


class KindController(sdk_controllers.BaseSdkResourceController):
    """Controller for /v1/kind/ endpoint"""

    __resource__ = resources.ResourceByRAModel(
        model_class=models.KindModel,
        process_filters=True,
        convert_underscore=False,
    )


class ResourcesController(sdk_controllers.BaseSdkNestedResourceController):
    """Controller for /v1/kind/<name>/resources/ endpoint"""

    __resource__ = resources.ResourceByRAModel(
        model_class=models.Resource,
        process_filters=True,
        convert_underscore=False,
    )

    def filter(self, parent_resource: models.KindModel, filters, order_by=None):
        self._verify_encrypted_request()
        query_filters = {"kind": dm_filters.EQ(parent_resource.kind)}
        request_node = self._request_node_uuid()
        if request_node is not None:
            query_filters["node"] = dm_filters.EQ(str(request_node))
        return models.Resource.objects.get_all(filters=query_filters)

    def create(self, parent_resource: models.KindModel, **kwargs):
        request_node = self._request_node_uuid()
        if request_node is not None and kwargs.get("node") is None:
            kwargs["node"] = request_node
        self._require_request_node(kwargs.get("node"))
        kind = parent_resource.kind
        if kwargs.get("kind", parent_resource).kind != kind:
            raise sdk_controllers.AgentAccessDenied()
        kwargs["kind"] = parent_resource
        res_uuid = kwargs.get("res_uuid")
        if res_uuid is not None:
            target = ua_models.TargetResource.objects.get_one_or_none(
                filters={"res_uuid": dm_filters.EQ(res_uuid)}
            )
            if target is not None and (target.uuid, target.kind) != (
                kwargs.get("uuid"),
                kind,
            ):
                raise sdk_controllers.AgentAccessDenied()
        return super().create(parent_resource=parent_resource, **kwargs)

    def get(self, uuid: sys_uuid.UUID, parent_resource: models.KindModel, **kwargs):
        if self._req.method == "GET":
            self._verify_encrypted_request()
        resource = models.Resource.objects.get_one(
            filters={
                "kind": dm_filters.EQ(parent_resource.kind),
                "uuid": dm_filters.EQ(str(uuid)),
            }
        )
        self._require_request_node(resource.node)
        return resource

    def update(
        self,
        parent_resource: models.KindModel,
        uuid: sys_uuid.UUID,
        **kwargs,
    ):
        if "node" in kwargs:
            self._require_request_node(kwargs["node"])
        if kwargs.pop("kind", parent_resource).kind != parent_resource.kind:
            raise sdk_controllers.AgentAccessDenied()
        kwargs.pop("res_uuid", None)
        return super().update(parent_resource, uuid, **kwargs)

    def delete(self, parent_resource: models.KindModel, uuid: sys_uuid.UUID):
        self._verify_encrypted_request()
        resource = self.get(uuid, parent_resource)
        resource.delete()
        if self._is_encryption_required():
            return resource
        return None


class UniversalAgentsController(sdk_controllers.BaseSdkResourceController):
    """Controller for /v1/agents/ endpoint"""

    __resource__ = resources.ResourceByRAModel(
        model_class=models.UniversalAgent,
        process_filters=True,
        convert_underscore=False,
        fields_permissions=field_p.FieldsPermissions(
            default=field_p.Permissions.RW,
            fields={
                # UPDATE only - CREATE stays RW so older clients that still
                # send their own initial status keep working: the value is
                # simply overridden below, not rejected.
                "status": {ra_c.UPDATE: field_p.Permissions.RO},
            },
        ),
    )

    def filter(self, filters, order_by=None):
        self._verify_encrypted_request()
        request_node = self._request_node_uuid()
        if request_node is not None:
            filters = dict(filters or {})
            filters["node"] = dm_filters.EQ(str(request_node))
        return super().filter(filters=filters, order_by=order_by)

    def get(self, uuid: sys_uuid.UUID, **kwargs):
        if self._req.method == "GET":
            self._verify_encrypted_request()
        agent = super().get(uuid, **kwargs)
        self._require_request_node(agent.node)
        return agent

    def create(self, **kwargs):
        """Create the agent, always starting it ACTIVE.

        The server decides the initial status, not the registering agent's
        own (client-side default) value. A client-supplied `status` is
        simply overridden here rather than rejected, so older clients that
        still send one don't break.
        """
        if "node" in kwargs:
            self._require_request_node(kwargs["node"])
        kwargs["status"] = c.AgentStatus.ACTIVE.value
        return super().create(**kwargs)

    def update(self, uuid: sys_uuid.UUID, **kwargs):
        """Update the agent, always (re)activating it.

        `status` is read-only over the API - an agent successfully calling
        this endpoint (e.g. on re-registration) is what proves it's alive,
        so the server activates it here rather than trusting a client-
        supplied `status` value.
        """
        if "node" in kwargs:
            self._require_request_node(kwargs["node"])
        kwargs["status"] = c.AgentStatus.ACTIVE.value
        return super().update(uuid, **kwargs)

    def delete(self, uuid: sys_uuid.UUID):
        self._verify_encrypted_request()
        agent = self.get(uuid)
        agent.delete()
        if self._is_encryption_required():
            return agent
        return None


class NodeVerifierController(sdk_controllers.BaseSdkResourceController):
    """Controller for /v1/node_verifiers/ endpoint"""

    __resource__ = resources.ResourceByRAModel(
        model_class=models.NodeVerifier,
        process_filters=True,
        convert_underscore=False,
    )

    @actions.get
    def verify(self, resource: models.NodeVerifier):
        """Verify that a node encryption key exists.

        The action automatically loads the resource. If the key doesn't
        exist, the framework raises an error. Successful execution confirms
        the key is valid and present in the database.

        Args:
            resource: The NodeVerifier model instance to verify.

        Returns:
            dict: {"valid": True} if the key exists.
        """
        return {"valid": True}


class NodesController(sdk_controllers.BaseSdkResourceController):
    """Controller for /v1/nodes/ endpoint"""

    __resource__ = resources.ResourceByRAModel(
        model_class=models.NodeEncryptionKey,
        process_filters=True,
        convert_underscore=False,
    )

    @actions.post
    def refresh_secret(self, resource: models.NodeEncryptionKey):
        _, key_base64 = crypto.generate_key_base64()
        resource.private_key = key_base64
        resource.save()

        return {"key": key_base64}
