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

import base64
import http
import uuid as sys_uuid

from cryptography import exceptions as crypto_exc
from restalchemy.api import controllers
from restalchemy.common import exceptions as ra_exc

from gcl_sdk.agents.universal.api import packers


class AgentAccessDenied(ra_exc.RestAlchemyException):
    code = http.HTTPStatus.FORBIDDEN
    message = "The resource is not owned by the requesting node."


class SdkEncryptionHeadersMixin:
    def _encryption_info(self) -> packers.BaseEncryptionInformation | None:
        context = getattr(self._req, "context", None)
        info = getattr(context, "encryption_information", None)
        if isinstance(info, packers.BaseEncryptionInformation):
            return info
        return None

    def _request_node_uuid(self) -> sys_uuid.UUID | None:
        info = self._encryption_info()
        if info is None or isinstance(info, packers.NoEncryptionInformation):
            return None
        return info.node_uuid

    def _require_request_node(self, node) -> None:
        request_node = self._request_node_uuid()
        if request_node is not None and str(request_node) != str(node):
            raise AgentAccessDenied()

    def _is_encryption_required(self) -> bool:
        info = self._encryption_info()
        return (
            info is not None
            and not isinstance(info, packers.NoEncryptionInformation)
            and info.is_requires_encryption()
        )

    def _verify_encrypted_request(self) -> None:
        if not self._is_encryption_required():
            return
        if self._req.content_type != packers.ENCRYPTED_JSON_CONTENT_TYPE:
            raise AgentAccessDenied()
        # RestAlchemy does not unpack the encrypted SDK body on GET or DELETE.
        packer = packers.ExordosAgentEncryptedJsonPacker(None, request=self._req)
        try:
            packer.unpack(self._req.body)
        except (crypto_exc.InvalidTag, ValueError) as error:
            raise AgentAccessDenied() from error

    def _apply_encryption_headers(self, headers):
        encryption_information = self._req.context.encryption_information
        if not encryption_information.is_requires_encryption():
            return headers

        headers["Content-Type"] = (
            self._req.content_type or packers.ENCRYPTED_JSON_CONTENT_TYPE
        )
        headers[packers.EXORDOS_NONCE_HEADER] = base64.b64encode(
            encryption_information.response_nonce
        ).decode()
        headers[packers.EXORDOS_NODE_UUID_HEADER] = str(
            encryption_information.node_uuid
        )
        return headers


class BaseSdkResourceController(
    SdkEncryptionHeadersMixin, controllers.BaseResourceController
):
    def process_result(self, result, status_code=200, headers=None, add_location=False):
        headers = headers or {}
        headers = self._apply_encryption_headers(headers)

        return super().process_result(
            result,
            status_code=status_code,
            headers=headers,
            add_location=add_location,
        )


class BaseSdkNestedResourceController(
    SdkEncryptionHeadersMixin, controllers.BaseNestedResourceController
):
    def process_result(self, result, status_code=200, headers=None, add_location=False):
        headers = headers or {}
        headers = self._apply_encryption_headers(headers)

        return super().process_result(
            result,
            status_code=status_code,
            headers=headers,
            add_location=add_location,
        )
