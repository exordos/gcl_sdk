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

import errno
import logging
import operator
import os
import re
import shutil
import subprocess
import time
import typing as tp
from urllib import parse
import uuid as sys_uuid
from xml.dom import minidom
from xml.etree import ElementTree as ET

import libvirt

try:
    import rawstor
except ModuleNotFoundError as error:
    if error.name != "rawstor":
        raise
    rawstor = None

from gcl_sdk.agents.universal.drivers import libvirt as libvirt_driver
from gcl_sdk.agents.universal.drivers import pool as pool_base

LOG = logging.getLogger(__name__)


def _rawstor_module():
    if rawstor is None:
        raise RuntimeError(
            "RawStor bindings are required for remote disks; run hypervisors init"
        )
    rawstor.initialize(insecure=True)
    return rawstor


# Matches `RuntimeDirectory=rawstor` and `--socket-path=/run/rawstor/%i.sock`
# in librawstor's rawstor-vhost@.service unit.
SOCKET_DIR = "/run/rawstor"
VHOST_UNIT_TEMPLATE = "rawstor-vhost@{}"

SOCKET_WAIT_TIMEOUT = 5.0
SOCKET_WAIT_INTERVAL = 0.1


class ExordosLocalHyperDriver(libvirt_driver.LibvirtPoolDriver):
    """A hypervisor that can also attach rawstor-backed volumes.

    Everything else (machine lifecycle, qcow2 volumes, local storage
    pools) is unchanged from `LibvirtPoolDriver` - the only difference is
    a volume scheduled onto a remote StorageCluster (`volume.
    storage_location` set): instead of a qcow2 file in a libvirt storage
    pool, it's a rawstor object exposed to the domain over a
    vhost-user-blk unix socket served by a per-volume `rawstor-vhost@<uuid>`
    systemd instance. This hypervisor never runs a rawstor backing store
    of its own.
    """

    def __init__(self, pool: pool_base.MachinePool, dry_run: bool = False):
        super().__init__(pool, dry_run=dry_run)
        self._vhost_refreshed_sizes = {}
        if not isinstance(self._spec, pool_base.ExordosLocalHyperDriverSpec):
            raise ValueError(f"Unsupported driver spec kind: {self._spec.KIND!r}")

    def _rawstor_address(self, volume: pool_base.MachineVolume) -> tp.Optional[str]:
        """The rawstor Location `volume` lives at, or None if it's qcow2.

        This hypervisor has no rawstor backing store of its own - a
        volume is rawstor-backed only when scheduled onto a remote
        StorageCluster, which carries its address explicitly on
        `volume.storage_location`.
        """
        if not volume.storage_location:
            return None
        account = sys_uuid.UUID(str(volume.project_id))
        uri = parse.urlsplit(volume.storage_location)
        endpoint = uri.netloc.rsplit("@", 1)[-1]
        return parse.urlunsplit(uri._replace(netloc=f"{account}@{endpoint}"))

    def _project_from_location(self, address: str) -> sys_uuid.UUID:
        account = parse.urlsplit(address).username or _rawstor_module().DEFAULT_ACCOUNT
        return sys_uuid.UUID(account)

    def _target_uri(self, volume_uuid: sys_uuid.UUID, address: str) -> str:
        return f"{address.removesuffix('/')}/{volume_uuid}"

    def _socket_path(self, volume_uuid: sys_uuid.UUID) -> str:
        return f"{SOCKET_DIR}/{volume_uuid}.sock"

    def _vhost_unit(self, volume_uuid: sys_uuid.UUID) -> str:
        return VHOST_UNIT_TEMPLATE.format(volume_uuid)

    def _uuid_from_socket_path(self, path: str) -> tp.Optional[sys_uuid.UUID]:
        name = path.rsplit("/", 1)[-1]
        if name.endswith(".sock"):
            name = name[: -len(".sock")]
        try:
            return sys_uuid.UUID(name)
        except ValueError:
            return None

    def _vhost_drop_in_dir(self, volume_uuid: sys_uuid.UUID) -> str:
        return f"/etc/systemd/system/{self._vhost_unit(volume_uuid)}.service.d"

    def _vhost_drop_in_path(self, volume_uuid: sys_uuid.UUID) -> str:
        return f"{self._vhost_drop_in_dir(volume_uuid)}/override.conf"

    def _write_remote_location_drop_in(
        self, volume_uuid: sys_uuid.UUID, storage_location: str
    ) -> None:
        """Point this volume's vhost-user backend at a remote StorageCluster.

        `rawstor-vhost@.service` defaults `LOCATION` to the local OST
        (`ost://127.0.0.1:7777`); a volume scheduled onto a remote
        cluster needs it overridden per-instance. The drop-in is also the
        only durable local record of the address - list_pool_resources/
        get_volume read it back to rediscover such a volume.
        """
        if any(ord(c) < 33 or ord(c) == 127 or c in '"\\%$' for c in storage_location):
            raise ValueError("Invalid RawStor storage location")
        drop_in_dir = self._vhost_drop_in_dir(volume_uuid)
        os.makedirs(drop_in_dir, exist_ok=True)
        with open(self._vhost_drop_in_path(volume_uuid), "w") as f:
            # The package's ExecStart appends /%i to LOCATION.
            f.write(
                f'[Service]\nEnvironment=LOCATION={storage_location.removesuffix("/")}\nEnvironment="EXTRA_ARGS=--insecure"\n'
            )
        subprocess.check_call(["systemctl", "daemon-reload"])

    def _remove_remote_location_drop_in(self, volume_uuid: sys_uuid.UUID) -> None:
        drop_in_dir = self._vhost_drop_in_dir(volume_uuid)
        if not os.path.isdir(drop_in_dir):
            return
        shutil.rmtree(drop_in_dir)
        subprocess.check_call(["systemctl", "daemon-reload"])

    def _read_remote_location(self, volume_uuid: sys_uuid.UUID) -> tp.Optional[str]:
        """Address recorded in this volume's vhost drop-in, if any."""
        try:
            with open(self._vhost_drop_in_path(volume_uuid)) as f:
                content = f.read()
        except FileNotFoundError:
            return None

        match = re.search(r"^Environment=LOCATION=(.+)$", content, re.MULTILINE)
        if not match:
            return None
        location = match.group(1).strip()
        return location.rstrip("/") + "/" if location.startswith("mds://") else location

    def _start_vhost(
        self,
        volume_uuid: sys_uuid.UUID,
        storage_location: tp.Optional[str] = None,
    ) -> None:
        if storage_location:
            self._write_remote_location_drop_in(volume_uuid, storage_location)

        unit = self._vhost_unit(volume_uuid)
        try:
            subprocess.check_call(["systemctl", "enable", "--now", unit])
        except subprocess.CalledProcessError as e:
            # The most common cause by far: rawstor-vhost's package (and
            # its rawstor-vhost@.service template) is only installed by
            # `exordos hypervisors init --with-rawstor`. Initializing an OST
            # separately does not install the vhost service template.
            raise RuntimeError(
                f"Failed to start {unit} - is the rawstor-vhost package "
                "installed on this hypervisor? Run "
                "`exordos hypervisors init --with-rawstor` to install it."
            ) from e
        self._wait_for_socket(self._socket_path(volume_uuid))

    def _wait_for_socket(self, socket_path: str) -> None:
        deadline = time.monotonic() + SOCKET_WAIT_TIMEOUT
        while not os.path.exists(socket_path):
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"rawstor-vhost socket {socket_path} did not appear "
                    f"within {SOCKET_WAIT_TIMEOUT}s"
                )
            time.sleep(SOCKET_WAIT_INTERVAL)

    def _enabled_or_running_vhosts(self) -> set[sys_uuid.UUID]:
        # A stopped but enabled instance would come back after reboot.
        volumes = set()
        for command, states in (
            ("list-units", "active,activating,reloading"),
            ("list-unit-files", "enabled,enabled-runtime"),
        ):
            result = subprocess.run(
                [
                    "systemctl",
                    command,
                    "--no-legend",
                    "--no-pager",
                    "--plain",
                    "--full",
                    f"--state={states}",
                    VHOST_UNIT_TEMPLATE.format("*") + ".service",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            for line in result.stdout.splitlines():
                if not line.strip():
                    continue
                unit = line.split()[0]
                try:
                    uid = sys_uuid.UUID(unit.partition("@")[2].removesuffix(".service"))
                except ValueError:
                    continue
                if unit == f"{self._vhost_unit(uid)}.service":
                    volumes.add(uid)
        return volumes

    def reconcile_vhosts(self) -> None:
        """Retire unused backends after all VM and disk operations."""
        if self._dry_run:
            return
        candidates = self._enabled_or_running_vhosts()
        if not candidates:
            return
        owners = self._volume_owners(self._domains_with_xml())
        for uid in candidates.difference(owners):
            try:
                # Only manage instances with a local RawStor location.
                # _stop_vhost checks both XML views again before disabling.
                if self._read_remote_location(uid) is not None:
                    self._stop_vhost(uid)
            except (OSError, subprocess.CalledProcessError, libvirt.libvirtError):
                LOG.exception("Unable to stop unused RawStor vhost %s", uid)

    def _stop_vhost(self, volume_uuid: sys_uuid.UUID) -> None:
        # Even a successful hot-unplug request can complete asynchronously.
        # Check all domains, including the next boot configuration, before
        # disabling a backend on detach, delete or a cleanup retry.
        for domain, xml in self._domains_with_xml():
            if self._find_rawstor_disk(xml, volume_uuid) is not None:
                raise OSError(errno.EBUSY, f"RawStor disk {volume_uuid} is attached")
            if domain.isPersistent():
                config = ET.fromstring(domain.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
                if self._find_rawstor_disk(config, volume_uuid) is not None:
                    raise OSError(
                        errno.EBUSY, f"RawStor disk {volume_uuid} is configured"
                    )

        self._vhost_refreshed_sizes.pop(volume_uuid, None)
        # `disable --now` on a unit that was never enabled is a no-op
        # (exit 0), so a nonzero exit here is a real failure to stop the
        # backend, not "it wasn't running" - letting it propagate is what
        # keeps delete_volume from removing the object out from under a
        # backend that's still (or still enabled to be) attached to it.
        result = subprocess.run(
            [
                "systemctl",
                "show",
                "--property=LoadState",
                "--value",
                self._vhost_unit(volume_uuid),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        if result.stdout.strip() != "not-found":
            subprocess.check_call(
                ["systemctl", "disable", "--now", self._vhost_unit(volume_uuid)]
            )

    def _find_rawstor_disk(
        self, domain: ET.Element, volume_uuid: sys_uuid.UUID
    ) -> tp.Optional[ET.Element]:
        socket_path = self._socket_path(volume_uuid)
        for disk in domain.findall(".//devices/disk"):
            if disk.get("type") != "vhostuser":
                continue
            source = disk.find("source")
            if source is not None and source.get("path") == socket_path:
                return disk
        return None

    def _volume_owners(self, domains):
        # A partial detach can leave only the next-boot definition. Keep
        # its owner visible for retries, preferring live disk positions.
        configs = [
            (domain, ET.fromstring(domain.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)))
            for domain, _ in domains
            if domain.isPersistent()
        ]
        return self._rawstor_attachments([*configs, *domains])

    def _rawstor_attachments(
        self,
        domains: tp.Collection[tp.Tuple[libvirt.virDomain, ET.Element]],
    ) -> tp.Dict[sys_uuid.UUID, tp.Tuple[libvirt.virDomain, int]]:
        """Map volume uuid -> (domain, disk index) for attached rawstor disks."""
        result = {}

        for domain, root in domains:
            idx = 0
            for disk in root.findall(".//devices/disk"):
                if disk.get("device") != "disk":
                    continue

                # idx must track this disk's position among *all* of the
                # domain's disks (matching the vd* letter _add_volumes_to_
                # domain gave it from the same enumerate()), not just
                # rawstor ones - a machine mixing qcow2 and rawstor disks
                # would otherwise report each rawstor disk's index as its
                # position among rawstor disks alone, undercounting it by
                # however many qcow2 disks precede it.
                if disk.get("type") != "vhostuser":
                    idx += 1
                    continue

                source = disk.find("source")
                path = source.get("path") if source is not None else None
                volume_uuid = self._uuid_from_socket_path(path) if path else None
                if volume_uuid is None:
                    LOG.warning(
                        "Unable to detect rawstor volume for disk %s",
                        ET.tostring(disk),
                    )
                    idx += 1
                    continue

                result[volume_uuid] = (domain, idx)
                idx += 1

        return result

    def _refresh_vhost_size(self, volume_uuid, size):
        # This cache only avoids redundant signals. After an agent restart every
        # backend is refreshed again; RawStor remains the source of disk size.
        if self._vhost_refreshed_sizes.get(volume_uuid) == size:
            return
        unit = self._vhost_unit(volume_uuid)
        active = subprocess.run(
            ["systemctl", "is-active", "--quiet", unit], check=False
        )
        if active.returncode in (3, 4):
            return  # An inactive backend reads the current size on startup.
        if active.returncode:
            raise subprocess.CalledProcessError(active.returncode, active.args)
        subprocess.check_call(
            ["systemctl", "kill", "--kill-whom=main", "--signal=HUP", unit]
        )
        self._vhost_refreshed_sizes[volume_uuid] = size

    def _observe_rawstor_size(self, volume_uuid, spec):
        try:
            self._refresh_vhost_size(volume_uuid, spec.size)
        except (OSError, subprocess.CalledProcessError):
            # A failed notification must not hide this disk or the rest of the
            # pool. The next reconciliation retries without acknowledging I/O.
            LOG.exception("Unable to refresh RawStor vhost size for %s", volume_uuid)
        return spec.size >> 30

    def _list_rawstor_volumes(
        self,
        domains: tp.Collection[tp.Tuple[libvirt.virDomain, ET.Element]],
    ) -> tp.List[pool_base.MachineVolume]:
        """RawStor-backed volumes attached to a domain on this hypervisor.

        This hypervisor has no rawstor backing store of its own, so every
        one of these lives on a remote StorageCluster - its vhost-user
        attachment is local (a domain disk, discovered via `attachments`),
        but its address is only recorded in the per-instance vhost drop-in
        `_start_vhost` wrote for it.
        """
        attachments = self._volume_owners(domains)
        volumes = []
        for volume_uuid, (domain, idx) in attachments.items():
            address = self._read_remote_location(volume_uuid)
            if address is None:
                continue

            volume = pool_base.MachineVolume(
                uuid=volume_uuid,
                machine=None if domain is None else sys_uuid.UUID(domain.UUIDString()),
                name=str(volume_uuid),
                project_id=self._project_from_location(address),
                index=idx if idx is not None else libvirt_driver.MAX_VOLUME_INDEX,
                storage_location=address,
            )
            try:
                spec = (
                    _rawstor_module()
                    .Target(self._target_uri(volume_uuid, address))
                    .spec()
                )
            except FileNotFoundError:
                continue
            except OSError:
                # Libvirt still owns the attachment. Leave size unknown until
                # the next inventory pass can read the remote object.
                LOG.exception("Unable to read RawStor volume %s", volume_uuid)
                volume.status = pool_base.VolumeStatus.ERROR.value
            else:
                volume.size = self._observe_rawstor_size(volume_uuid, spec)
                volume.status = pool_base.VolumeStatus.ACTIVE.value
            volumes.append(volume)

        return volumes

    def _ensure_shared_memory(self, domain, domain_xml):
        root = ET.fromstring(domain_xml)
        access = root.find("memoryBacking/access")
        if access is not None and access.get("mode") == "shared":
            return domain
        if domain.isActive():
            raise RuntimeError(
                "RawStor disks require shared memory. Shut down and start this "
                "VM before attaching the disk; shared memory cannot be added live."
            )
        document = minidom.parseString(domain_xml)
        libvirt_driver.XMLLibvirtInstance.domain_set_shared_memory(document)
        return self._client.defineXML(document.toxml())

    @libvirt_driver.dry_run_decorator()
    def start_machine(self, machine: pool_base.Machine) -> None:
        domain = self._client.lookupByUUIDString(str(machine.uuid))
        domain_xml = domain.XMLDesc()
        if not domain.isActive():
            # Upgrade legacy definitions before their next cold start.
            self._ensure_shared_memory(domain, domain_xml)
        root = ET.fromstring(domain_xml)
        for disk in root.findall("./devices/disk[@type='vhostuser']"):
            source = disk.find("source")
            path = source.get("path") if source is not None else None
            volume_uuid = self._uuid_from_socket_path(path) if path else None
            if volume_uuid is None or path != self._socket_path(volume_uuid):
                continue
            if self._read_remote_location(volume_uuid) is None:
                raise RuntimeError(
                    f"Missing RawStor backend configuration for volume {volume_uuid}"
                )
            self._start_vhost(volume_uuid)
        super().start_machine(machine)

    def _add_volumes_to_domain(
        self,
        domain: "libvirt_driver.XMLLibvirtInstance",
        machine: pool_base.Machine,
        volumes: tp.Iterable[pool_base.MachineVolume],
        legacy_machine: bool = False,
    ) -> None:
        volumes = tuple(volumes)
        rawstor_addresses = {v.uuid: self._rawstor_address(v) for v in volumes}

        domain.set_shared_memory()

        pool_info_cache: tp.Dict[
            str, tp.Tuple["libvirt_driver.StoragePoolType", str]
        ] = {}
        for i, volume in enumerate(volumes):
            device = "vd" + chr(ord("a") + i)

            if rawstor_addresses[volume.uuid] is not None:
                self._start_vhost(
                    volume.uuid, storage_location=rawstor_addresses[volume.uuid]
                )
                domain.add_vhostuser_disk(
                    socket_path=self._socket_path(volume.uuid),
                    device=device,
                    bus="virtio",
                )
                continue

            pool_name = self._storage_pool_name_for(volume)
            if pool_name not in pool_info_cache:
                storage_pool = self._client.storagePoolLookupByName(pool_name)
                storage_pool_xml = ET.fromstring(storage_pool.XMLDesc())
                pool_info_cache[pool_name] = (
                    libvirt_driver.StoragePoolType(storage_pool_xml.get("type")),
                    storage_pool_xml.find("target").find("path").text,
                )
            pool_type, pool_path = pool_info_cache[pool_name]

            if not legacy_machine:
                domain.add_disk(
                    image_path=f"{pool_path}/{pool_type.volume_name(volume.name)}",
                    device=device,
                    bus="virtio",
                )
            else:
                # TODO(akremenetsky): Remove this snippet one day
                legacy_volume_name = pool_type.legacy_volume_name(
                    volume.name, machine.uuid
                )
                domain.add_disk(
                    image_path=f"{pool_path}/{legacy_volume_name}",
                    device=device,
                    bus="virtio",
                )

    def list_pool_resources(
        self,
    ) -> tp.Tuple[
        pool_base.MachinePool,
        tp.Collection[pool_base.AbstractStoragePool],
        tp.Collection[tp.Tuple[pool_base.Machine, tp.Tuple[pool_base.Port, ...]]],
        tp.Collection[pool_base.MachineVolume],
    ]:
        pool = self.get_pool_info()
        domains = self._domains_with_xml()
        machines = self._list_machines(domains)

        volumes = list(self._list_rawstor_volumes(domains))
        storage_pools = []

        if self._storage_pool_names():
            # Some volumes of this pool are qcow2-backed (including any
            # pre-existing disk adopted from before this pool existed,
            # e.g. the core bootstrap VM's) - LibvirtPoolDriver already
            # knows how to discover those.
            qcow2_pools, qcow2_volumes = self._list_local_storage(domains)
            storage_pools.extend(qcow2_pools)
            volumes.extend(qcow2_volumes)

        return pool, tuple(storage_pools), machines, volumes

    def list_volumes(
        self, machine: tp.Optional[pool_base.Machine] = None
    ) -> tp.Iterable[pool_base.MachineVolume]:
        domains = self._domains_with_xml()
        volumes = self._list_rawstor_volumes(domains)

        if self._storage_pool_names():
            volumes.extend(self._list_local_volumes(domains))

        if machine is None:
            return volumes

        # Return volumes sorted by index for specific machine.
        # Otherwise volumes can be shuffled during machine recreation.
        machine_volumes = [v for v in volumes if v.machine == machine.uuid]
        machine_volumes.sort(key=operator.attrgetter("index"))
        return machine_volumes

    def get_volume(self, volume: sys_uuid.UUID) -> pool_base.MachineVolume:
        domains = self._domains_with_xml()
        attachments = self._volume_owners(domains)

        # RawStor-backed only ever means scheduled onto a remote
        # StorageCluster (see _list_rawstor_volumes) - this hypervisor has
        # no rawstor backing store of its own.
        remote_address = self._read_remote_location(volume)
        if remote_address is not None:
            target = _rawstor_module().Target(self._target_uri(volume, remote_address))
            try:
                spec = target.spec()
            except FileNotFoundError:
                pass
            else:
                domain, idx = attachments.get(volume, (None, None))
                machine_uuid = (
                    None if domain is None else sys_uuid.UUID(domain.UUIDString())
                )
                return pool_base.MachineVolume(
                    uuid=volume,
                    machine=machine_uuid,
                    name=str(volume),
                    project_id=self._project_from_location(remote_address),
                    size=self._observe_rawstor_size(volume, spec),  # in GB
                    index=idx if idx is not None else libvirt_driver.MAX_VOLUME_INDEX,
                    status=pool_base.VolumeStatus.ACTIVE.value,
                    storage_location=remote_address,
                )

        # Not a rawstor object - maybe a qcow2 volume (including a
        # pre-existing disk adopted from before this pool existed, e.g.
        # the core bootstrap VM's).
        if self._storage_pool_names():
            for observed in self._list_local_volumes(domains):
                if observed.uuid == volume:
                    return observed

        raise pool_base.VolumeNotFoundError(volume=volume)

    @libvirt_driver.dry_run_decorator()
    def create_volume(self, volume: pool_base.MachineVolume) -> pool_base.MachineVolume:
        address = self._rawstor_address(volume)
        if address is None:
            return super().create_volume(volume)

        target = _rawstor_module().Target(self._target_uri(volume.uuid, address))
        try:
            spec = target.spec()
        except FileNotFoundError as error:
            raise RuntimeError(
                "Waiting for the Core agent to create the RawStor object"
            ) from error
        if spec.size != volume.size << 30:
            raise RuntimeError(
                "Waiting for the Core agent to apply the RawStor object size"
            )

        # Record the address now, not only when the volume gets attached
        # (_start_vhost): this drop-in is the only durable local record
        # of it (this hypervisor has no local rawstor store to probe by
        # uuid), so a volume created but not yet attached to a machine
        # must still be discoverable by get_volume/list_pool_resources.
        self._write_remote_location_drop_in(volume.uuid, address)

        volume.status = pool_base.VolumeStatus.ACTIVE.value
        LOG.debug("The rawstor volume %s has been created", volume.uuid)
        return volume

    @libvirt_driver.dry_run_decorator()
    def delete_volume(self, volume: pool_base.MachineVolume) -> None:
        address = self._rawstor_address(volume)
        if address is None:
            return super().delete_volume(volume)

        # The vhost-user backend is an attachment of the volume: don't
        # leave it running against an object that's about to disappear.
        # Idempotent - disabling a unit that was never enabled (the
        # volume may already have been detached, or never attached at
        # all) is a no-op - but a real failure to stop it must abort the
        # delete rather than orphan an enabled unit.
        self._stop_vhost(volume.uuid)
        self._remove_remote_location_drop_in(volume.uuid)

        LOG.debug("The rawstor volume %s has been deleted", volume.uuid)

    @libvirt_driver.dry_run_decorator()
    def attach_volume(self, volume: pool_base.MachineVolume) -> None:
        """Attach the volume."""
        if volume.machine is None:
            raise ValueError("Cannot attach volume without machine")

        address = self._rawstor_address(volume)
        if address is None:
            return super().attach_volume(volume)

        try:
            domain = self._client.lookupByUUIDString(str(volume.machine))
        except libvirt.libvirtError as e:
            if e.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN:
                raise pool_base.MachineNotFoundError(machine=volume.machine)
            raise

        domain_xml = domain.XMLDesc()
        domain_element = ET.fromstring(domain_xml)
        if self._find_rawstor_disk(domain_element, volume.uuid) is not None:
            raise pool_base.VolumeAlreadyAttachedError(
                volume=volume.uuid, machine=volume.machine
            )

        domain = self._ensure_shared_memory(domain, domain_xml)
        devices = len(domain_element.findall(".//devices/disk"))
        device_name = "vd" + chr(ord("a") + devices)
        disk_xml = libvirt_driver.XMLLibvirtInstance.vhostuser_disk_xml(
            self._socket_path(volume.uuid), device_name
        )

        flags = libvirt.VIR_DOMAIN_AFFECT_CONFIG
        if domain.isActive():
            flags |= libvirt.VIR_DOMAIN_AFFECT_LIVE

        self._start_vhost(volume.uuid, storage_location=address)

        try:
            domain.attachDeviceFlags(disk_xml, flags)
        except libvirt.libvirtError as e:
            if e.get_error_code() == libvirt.VIR_ERR_OPERATION_INVALID:
                raise pool_base.VolumeAlreadyAttachedError(
                    volume=volume.uuid, machine=volume.machine
                )
            raise RuntimeError(f"Unable to attach RawStor volume {volume.uuid}") from e

    @libvirt_driver.dry_run_decorator()
    def detach_volume(self, volume: pool_base.MachineVolume) -> None:
        """Detach the volume."""
        if volume.machine is None:
            raise ValueError("Cannot detach volume without machine")

        if self._rawstor_address(volume) is None:
            return super().detach_volume(volume)

        try:
            domain = self._client.lookupByUUIDString(str(volume.machine))
        except libvirt.libvirtError as e:
            if e.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN:
                raise pool_base.MachineNotFoundError(machine=volume.machine)
            raise

        flags = 0
        disk = None
        if domain.isActive():
            disk = self._find_rawstor_disk(ET.fromstring(domain.XMLDesc()), volume.uuid)
            if disk is not None:
                flags |= libvirt.VIR_DOMAIN_AFFECT_LIVE
        if domain.isPersistent():
            config = ET.fromstring(domain.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
            configured = self._find_rawstor_disk(config, volume.uuid)
            if configured is not None:
                flags |= libvirt.VIR_DOMAIN_AFFECT_CONFIG
                if disk is None:
                    disk = configured
        if disk is None:
            raise pool_base.VolumeNotAttachedError(
                volume=volume.uuid, machine=volume.machine
            )

        try:
            domain.detachDeviceFlags(ET.tostring(disk, "unicode"), flags)
        except libvirt.libvirtError as e:
            if e.get_error_code() == libvirt.VIR_ERR_OPERATION_INVALID:
                raise pool_base.VolumeNotAttachedError(
                    volume=volume.uuid, machine=volume.machine
                )
            raise RuntimeError(f"Unable to detach RawStor volume {volume.uuid}") from e

        self._stop_vhost(volume.uuid)

    @libvirt_driver.dry_run_decorator()
    def resize_volume(self, volume: pool_base.MachineVolume) -> None:
        """Resize the volume."""
        address = self._rawstor_address(volume)
        if address is None:
            return super().resize_volume(volume)
        if not address.startswith("mds://"):
            raise pool_base.VolumeResizeNotSupportedError(volume=volume.uuid)
        target = _rawstor_module().Target(self._target_uri(volume.uuid, address))
        spec = target.spec()
        size = volume.size << 30
        if size < spec.size or size % spec.chunk_size:
            raise ValueError("RawStor disks can only grow by whole chunks")
        if spec.size < size:
            raise RuntimeError(
                "Waiting for the Core agent to resize the RawStor object"
            )
        self._refresh_vhost_size(volume.uuid, spec.size)
