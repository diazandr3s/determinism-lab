"""Direct, forward-compatible access to the controller-side host registry."""

from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import pathlib
import shutil
import threading
import time
import uuid
from typing import Any, Callable

from .errors import HostNotFound, ValidationError
from .util import atomic_write_json, load_json, validate_ssh_target, validate_slug


_LOCK = threading.RLock()
_SOURCE_TO_RUNTIME = {
    "auto": "sim",          # safe placeholder until a capability probe chooses a real source
    "hsb": "roce",
    "usb": "v4l2",
    "v4l2": "v4l2",
    "synthetic": "sim",
    "roce": "roce",
    "sim": "sim",
}
_LEGACY_FAMILY_KEYS = {
    "IGX Thor T7000": "igx-thor-t7000",
    "IGX Thor Mini": "igx-thor-t5000",
    "DGX Spark": "dgx-spark",
}


class RegistryFileLock:
    """Small cross-platform lock shared by labctl and the dashboard process.

    A stale-looking lock is never stolen automatically: PID reuse and network filesystems make
    age-based deletion capable of corrupting a live registry. The operator gets a bounded error
    and must verify the recorded PID before removing a genuinely abandoned lock.
    """

    def __init__(self, registry_path: pathlib.Path, *, timeout: float = 10.0,
                 poll_interval: float = 0.05):
        self.path = registry_path.with_name(registry_path.name + ".lock")
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.token = str(uuid.uuid4())
        self._identity: tuple[int, int] | None = None

    def __enter__(self) -> "RegistryFileLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                if time.monotonic() >= deadline:
                    owner = "unknown"
                    try:
                        value = json.loads(self.path.read_text(encoding="utf-8"))
                        owner = str(value.get("pid", "unknown"))
                    except (OSError, json.JSONDecodeError, AttributeError):
                        pass
                    raise ValidationError(
                        f"timed out waiting for registry lock {self.path} (recorded PID {owner}); "
                        "verify that PID is not a live dashboard/labctl writer before removing "
                        "the lock file"
                    )
                time.sleep(self.poll_interval)
                continue
            try:
                stat = os.fstat(fd)
                self._identity = (stat.st_dev, stat.st_ino)
                payload = (json.dumps({
                    "pid": os.getpid(),
                    "created_at": time.time(),
                    "token": self.token,
                }, sort_keys=True) + "\n").encode()
                os.write(fd, payload)
                os.fsync(fd)
            except Exception:
                os.close(fd)
                with contextlib.suppress(OSError):
                    self.path.unlink()
                raise
            os.close(fd)
            return self

    def __exit__(self, *_exc: object) -> None:
        # Do not unlink a replacement lock created after somebody manually removed ours. Both the
        # filesystem identity and the unpredictable token must still belong to this acquisition.
        try:
            stat = self.path.stat()
            value = json.loads(self.path.read_text(encoding="utf-8"))
            if self._identity == (stat.st_dev, stat.st_ino) and value.get("token") == self.token:
                self.path.unlink()
        except (OSError, json.JSONDecodeError, AttributeError):
            pass


class HostRegistry:
    """Preserve unknown/new keys so old and new dashboard schemas can coexist."""

    def __init__(self, path: pathlib.Path, *, lock_timeout: float = 10.0,
                 lock_poll_interval: float = 0.05):
        self.path = path
        self.lock_timeout = lock_timeout
        self.lock_poll_interval = lock_poll_interval

    def _file_lock(self) -> RegistryFileLock:
        return RegistryFileLock(
            self.path, timeout=self.lock_timeout, poll_interval=self.lock_poll_interval
        )

    def _read_normalized(self) -> tuple[list[dict[str, Any]], bool]:
        data = load_json(self.path, [])
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise ValidationError(f"{self.path} must contain a JSON array of host objects")
        hosts: list[dict[str, Any]] = []
        migrated = False
        host_ids: set[int] = set()
        device_uuids: set[str] = set()
        aliases: set[str] = set()
        for index, raw in enumerate(data):
            host = dict(raw)
            host_id = host.get("host_id")
            if isinstance(host_id, bool) or not isinstance(host_id, int) or not 1 <= host_id <= 255:
                raise ValidationError(
                    f"registry row {index} has invalid host_id {host_id!r}; expected 1..255"
                )
            if host_id in host_ids:
                raise ValidationError(f"registry contains duplicate host_id {host_id}")
            host_ids.add(host_id)

            alias = host.get("alias")
            name = host.get("name")
            if not isinstance(alias, str):
                raise ValidationError(f"registry row {index} is missing a valid SSH alias")
            validate_ssh_target(alias)
            if not isinstance(name, str) or not name.strip():
                raise ValidationError(f"registry row {index} is missing a non-empty name")
            try:
                name.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValidationError(
                    f"registry row {index} name is not valid UTF-8 text") from exc
            if (len(name.strip()) > 60
                    or any(ord(character) < 32 or ord(character) == 127
                           for character in name)):
                raise ValidationError(
                    f"registry row {index} name must be 1..60 characters without controls")
            alias_key = alias.casefold()
            if alias_key in aliases:
                raise ValidationError(f"registry contains duplicate SSH alias {alias!r}")
            aliases.add(alias_key)

            raw_uuid = host.get("device_uuid")
            if raw_uuid in (None, ""):
                host["device_uuid"] = str(uuid.uuid4())
                migrated = True
            else:
                try:
                    canonical_uuid = str(uuid.UUID(str(raw_uuid)))
                except (ValueError, TypeError, AttributeError) as exc:
                    raise ValidationError(
                        f"registry row {index} has invalid device_uuid {raw_uuid!r}; repair it "
                        "before reusing this device identity"
                    ) from exc
                if canonical_uuid != raw_uuid:
                    host["device_uuid"] = canonical_uuid
                    migrated = True
            device_uuid = str(host["device_uuid"])
            if device_uuid in device_uuids:
                raise ValidationError(f"registry contains duplicate device_uuid {device_uuid}")
            device_uuids.add(device_uuid)

            source = host.get("source", "roce")
            if source not in _SOURCE_TO_RUNTIME:
                raise ValidationError(
                    f"registry row {index} has unsupported source {source!r}; "
                    "use roce, v4l2, or sim"
                )
            canonical_source = _SOURCE_TO_RUNTIME[source]
            if canonical_source != source:
                host["source"] = canonical_source
                migrated = True
            family = host.get("family", "")
            if family in _LEGACY_FAMILY_KEYS:
                host["family"] = _LEGACY_FAMILY_KEYS[family]
                migrated = True
            if "setup_complete" not in host:
                host["setup_complete"] = True
                migrated = True
            if not isinstance(host.get("setup_complete"), bool):
                raise ValidationError(f"registry row {index} setup_complete must be boolean")
            if "readiness" not in host:
                host["readiness"] = {
                    "status": "legacy_ready" if host["setup_complete"] else "not_started",
                    "application_data": "ready" if host["setup_complete"] else "unknown",
                    "migrated_from_setup_complete": True,
                }
                migrated = True
            elif not isinstance(host.get("readiness"), dict):
                raise ValidationError(f"registry row {index} readiness must be an object")
            hosts.append(host)
        return hosts, migrated

    def list(self) -> list[dict[str, Any]]:
        with _LOCK, self._file_lock():
            hosts, migrated = self._read_normalized()
            if migrated:
                self._save(hosts)
            return hosts

    def _save(self, hosts: list[dict[str, Any]]) -> None:
        # Match the dashboard's recovery convention. Atomic replace prevents a partial current
        # generation; the backup preserves the last readable generation for manual recovery.
        if self.path.is_file():
            backup = self.path.with_name(self.path.name + ".bak")
            shutil.copy2(self.path, backup)
        atomic_write_json(self.path, hosts)

    def _mutate(self, callback: Any) -> Any:
        with _LOCK, self._file_lock():
            hosts, migrated = self._read_normalized()
            result = callback(hosts)
            # Always save after a requested mutation; this also persists any legacy migration in
            # the exact same cross-process read-modify-write transaction.
            self._save(hosts)
            return result

    def add(
        self,
        *,
        alias: str,
        name: str,
        family: str = "",
        source: str = "auto",
        resolve_address: Callable[[str], str] | None = None,
    ) -> dict[str, Any]:
        alias = validate_ssh_target(alias)
        name = name.strip()
        if not name or len(name) > 60:
            raise ValidationError("host name must be between 1 and 60 characters")
        try:
            name.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValidationError("host name must be valid UTF-8 text") from exc
        if any(ord(character) < 32 or ord(character) == 127 for character in name):
            raise ValidationError("host name must not contain control characters")
        if family and family not in {"auto", "unknown"}:
            validate_slug(family, label="family")
        if source not in _SOURCE_TO_RUNTIME:
            raise ValidationError("source must be auto, hsb, usb, or synthetic")
        def mutate(hosts: list[dict[str, Any]]) -> dict[str, Any]:
            if any(str(host.get("alias", "")).casefold() == alias.casefold() for host in hosts):
                raise ValidationError(f"SSH target {alias!r} is already registered")
            if resolve_address is not None:
                candidate = str(resolve_address(alias)).strip().rstrip(".").casefold()
                if not candidate:
                    raise ValidationError(f"SSH target {alias!r} did not resolve to a hostname")
                for host in hosts:
                    existing_alias = str(host.get("alias", ""))
                    existing = str(resolve_address(existing_alias)).strip().rstrip(".").casefold()
                    if existing == candidate:
                        raise ValidationError(
                            f"SSH target {alias!r} resolves to {candidate!r}, already registered "
                            f"as {existing_alias!r}"
                        )
            used = {int(host.get("host_id", 0)) for host in hosts}
            host_id = next((candidate for candidate in range(1, 256) if candidate not in used), None)
            if host_id is None:
                raise ValidationError("the v3 wire format has no free host IDs")
            entry = {
                "host_id": host_id,
                "device_uuid": str(uuid.uuid4()),
                "name": name,
                "alias": alias,
                "family": "" if family in {"auto", "unknown"} else family,
                "source": _SOURCE_TO_RUNTIME[source],
                "setup_complete": False,
                "readiness": {},
            }
            hosts.append(entry)
            return entry
        return self._mutate(mutate)

    def remove(self, identifier: str) -> dict[str, Any]:
        def mutate(hosts: list[dict[str, Any]]) -> dict[str, Any]:
            match = self.resolve(identifier, hosts=hosts)
            remaining = [host for host in hosts if host is not match]
            hosts[:] = remaining
            return match
        return self._mutate(mutate)

    def resolve(
        self, identifier: str, *, hosts: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        hosts = self.list() if hosts is None else hosts
        matches = [
            host
            for host in hosts
            if str(host.get("host_id")) == identifier
            or host.get("device_uuid") == identifier
            or host.get("alias") == identifier
            or host.get("name") == identifier
        ]
        if not matches:
            raise HostNotFound(f"host {identifier!r} is not registered")
        if len(matches) != 1:
            raise ValidationError(
                f"host {identifier!r} matched {len(matches)} registry entries; use host ID or UUID"
            )
        return matches[0]

    def update(self, identifier: str, **fields: Any) -> dict[str, Any]:
        def mutate(hosts: list[dict[str, Any]]) -> dict[str, Any]:
            host = self.resolve(identifier, hosts=hosts)
            host.update(fields)
            return host
        return self._mutate(mutate)

    def mutate_readiness(
        self,
        identifier: str,
        callback: Callable[[dict[str, Any]], bool | None],
    ) -> dict[str, Any]:
        """Atomically update nested readiness and, when requested, its legacy setup alias.

        The callback runs while the cross-process registry lock is held.  Returning ``True`` or
        ``False`` updates ``setup_complete`` in the same write; returning ``None`` preserves it.
        """
        def mutate(hosts: list[dict[str, Any]]) -> dict[str, Any]:
            host = self.resolve(identifier, hosts=hosts)
            readiness = dict(host.get("readiness") or {})
            setup_complete = callback(readiness)
            host["readiness"] = readiness
            if setup_complete is not None:
                host["setup_complete"] = setup_complete
            return host
        return self._mutate(mutate)

    def set_probe(self, identifier: str, probe: dict[str, Any]) -> dict[str, Any]:
        selected = probe.get("selected_source")
        if selected not in _SOURCE_TO_RUNTIME:
            raise ValidationError(f"probe selected an unsupported source {selected!r}")
        source = _SOURCE_TO_RUNTIME[selected]
        capabilities = dict(probe.get("capabilities") or {})
        hsb_ip = probe.get("hsb", {}).get("ip")
        sensor_number = probe.get("hsb", {}).get("sensor_number")
        if hsb_ip is not None:
            try:
                address = ipaddress.ip_address(str(hsb_ip))
            except ValueError as exc:
                raise ValidationError(f"probe returned invalid HSB IP {hsb_ip!r}") from exc
            if address.version != 4:
                raise ValidationError("probe HSB IP must be IPv4")
            hsb_ip = str(address)
        if sensor_number is not None and (
            isinstance(sensor_number, bool) or not isinstance(sensor_number, int)
            or not 0 <= sensor_number <= 7
        ):
            raise ValidationError("probe sensor_number must be an integer from 0 through 7")
        def mutate(hosts: list[dict[str, Any]]) -> dict[str, Any]:
            current = self.resolve(identifier, hosts=hosts)
            readiness = dict(current.get("readiness") or {})
            readiness.update({
                "connectivity": "ready",
                "source_probe": "ready",
                "selected_source": probe["selected_source"],
                "rt_kernel": bool(capabilities.get("rt_kernel")),
            })
            current.update({
                "source": source,
                "capabilities": capabilities,
                "last_probe": probe.get("probed_at"),
                "readiness": readiness,
            })
            if hsb_ip:
                current["hsb_ip"] = hsb_ip
            if sensor_number is not None:
                current["expander"] = sensor_number
            if probe.get("usb", {}).get("device"):
                current["video_device"] = probe["usb"]["device"]
            return current
        return self._mutate(mutate)
