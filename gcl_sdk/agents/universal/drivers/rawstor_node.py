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

import os
import pathlib
import pwd
import subprocess
from urllib.parse import urlparse

from restalchemy.dm import properties
from restalchemy.dm import types
from restalchemy.dm import types_dynamic

from gcl_sdk.agents.universal.drivers import exceptions as driver_exc
from gcl_sdk.agents.universal.drivers import meta
from gcl_sdk.agents.universal.drivers import rawstor_tls
from gcl_sdk.agents.universal.drivers import rawstor_specs
from gcl_sdk.agents.universal.drivers import storage_capacity
from gcl_sdk.agents.universal.drivers.rawstor_cluster import _TOPOLOGY_WEIGHT
from gcl_sdk.agents.universal.drivers.rawstor_cluster import _write_if_changed

OST_CONFIG_DIR = pathlib.Path("/etc/rawstor/ost")
OST_UNIT_DIR = pathlib.Path("/etc/systemd/system")


def _prepare_file_backing(path):
    """Create a dedicated backing without following filesystem symlinks."""
    account = pwd.getpwnam("rawstor")
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        parts = pathlib.Path(path).parts[1:]
        for index, part in enumerate(parts):
            try:
                os.mkdir(part, mode=0o755, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
            )
            os.close(fd)
            fd = child
            if index == len(parts) - 1:
                os.fchown(fd, account.pw_uid, account.pw_gid)
                os.fchmod(fd, 0o750)
    finally:
        os.close(fd)


class MetaStorageNode(meta.MetaDataPlaneModel):
    cluster = properties.property(types.UUID(), required=True)
    agent = properties.property(types.AllowNone(types.UUID()), default=None)
    driver_spec = properties.property(
        types_dynamic.KindModelSelectorType(
            types_dynamic.KindModelType(rawstor_specs.RawstorNodeAgentSpec),
        ),
        required=True,
    )
    status = properties.property(
        types.Enum(["NEW", "IN_PROGRESS", "ACTIVE", "ERROR"]), default="NEW"
    )

    @property
    def unit_name(self):
        return f"rawstor-ost@{self.uuid}.service"

    def _configure(self):
        path = storage_capacity.validate_ost_configuration(
            self.driver_spec.location, self.driver_spec.bind_address
        )
        if self.driver_spec.location.startswith("file://"):
            _prepare_file_backing(path)
            dropin = f"[Service]\nReadWritePaths={path}\n"
        else:
            # Native storage backends manage devices and require root.
            # RawStor validates the URI; backing stores are provisioned externally.
            dropin = "[Service]\nUser=root\nGroup=root\n"
        directory, _ = rawstor_tls.install(
            "ost-" + str(self.uuid), self.driver_spec.tls.get("service")
        )
        dropin += rawstor_tls.service_environment(directory)
        mds = urlparse(self.driver_spec.mds)
        advertised = urlparse(self.driver_spec.endpoint)
        for parsed, scheme in ((mds, "mds"), (advertised, "ost")):
            if (
                parsed.scheme != scheme
                or parsed.path not in ("", "/")
                or parsed.username
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError(f"Expected {scheme}://host:port")
            storage_capacity.validate_bind_address(parsed.netloc)
        domain = self.driver_spec.failure_domain_path
        if (
            not 1 <= len(domain.split("/")) <= 4
            or any(p in ("", ".", "..") for p in domain.split("/"))
            or any(c.isspace() for c in domain)
        ):
            raise ValueError("Invalid OST failure domain path")
        config = OST_CONFIG_DIR / f"{self.uuid}.conf"
        previous_config = config.read_text() if config.exists() else None
        config_changed = rawstor_cluster._write_if_changed(
            config,
            f'BIND_ADDR={self.driver_spec.bind_address}\nLOCATION={self.driver_spec.location}\nMDS={self.driver_spec.mds}\nADVERTISE={self.driver_spec.endpoint}\nDOMAIN_PATH={domain}\nWEIGHT={_TOPOLOGY_WEIGHT}\nEXTRA_ARGS=""\n',
        )
        unit_config = OST_UNIT_DIR / f"{self.unit_name}.d" / "exordos.conf"
        previous_unit = unit_config.read_text() if unit_config.exists() else None
        unit_changed = rawstor_cluster._write_if_changed(unit_config, dropin)
        try:
            if unit_changed:
                subprocess.run(["systemctl", "daemon-reload"], check=True)
            subprocess.run(["systemctl", "enable", "--now", self.unit_name], check=True)
            if unit_changed or (config_changed and previous_config is not None):
                subprocess.run(["systemctl", "restart", self.unit_name], check=True)
        except subprocess.CalledProcessError:
            for path, content in (
                (config, previous_config),
                (unit_config, previous_unit),
            ):
                if content is None:
                    path.unlink(missing_ok=True)
                else:
                    rawstor_cluster._write_if_changed(path, content)
            subprocess.run(["systemctl", "daemon-reload"], check=False)
            raise
        if previous_config is not None:
            rawstor_tls.reload_if_changed(directory, self.unit_name)
        self.restore_from_dp()

    def restore_from_dp(self, **kwargs):
        config = OST_CONFIG_DIR / f"{self.uuid}.conf"
        if not config.exists():
            raise driver_exc.ResourceNotFound(resource=self)
        values = dict(line.split("=", 1) for line in config.read_text().splitlines())
        self.driver_spec.bind_address = values["BIND_ADDR"]
        self.driver_spec.location = values["LOCATION"]
        active = subprocess.run(
            ["systemctl", "is-active", "--quiet", self.unit_name], check=False
        )
        if active.returncode:
            raise driver_exc.ResourceNotFound(resource=self)
        self.driver_spec.mds = values["MDS"]
        self.driver_spec.endpoint = values["ADVERTISE"]
        self.driver_spec.failure_domain_path = values["DOMAIN_PATH"]
        self.status = "ACTIVE"

    def dump_to_dp(self, **kwargs):
        self._configure()

    def update_on_dp(self, **kwargs):
        self._configure()

    def delete_from_dp(self, **kwargs):
        subprocess.run(["systemctl", "disable", "--now", self.unit_name], check=True)
        dropin = OST_UNIT_DIR / f"{self.unit_name}.d" / "exordos.conf"
        rawstor_tls.remove("ost-" + str(self.uuid))
        dropin.unlink(missing_ok=True)
        (OST_CONFIG_DIR / f"{self.uuid}.conf").unlink(missing_ok=True)
        subprocess.run(["systemctl", "daemon-reload"], check=True)


class StorageNodeAgentDriver(meta.MetaFileStorageAgentDriver):
    __model_map__ = {"storage_node": MetaStorageNode}

    def delete(self, resource):
        # Stop the registrar even when its endpoint is unreachable; graceful
        # shutdown notifies the MDS that this OST is leaving.
        model = MetaStorageNode.from_ua_resource(resource)
        model.delete_from_dp()
        self._delete_from_meta(resource.kind, resource.uuid)
