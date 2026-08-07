"""Direct, forward-compatible access to the controller-side host registry."""

from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import json
import os
import pathlib
import re
import shutil
import tempfile
import threading
import time
import uuid
from typing import Any, Callable

from .errors import HostNotFound, ValidationError
from .source_validation import (
    PHYSICAL_SOURCE_POLICY,
    current_validated_sources,
    derive_qualification_scope,
)
from .util import atomic_write_json, load_json, validate_ssh_target, validate_slug
from .v4l2 import (
    MAX_V4L2_DEVICES,
    MAX_V4L2_ENUMERATION_BYTES,
    MAX_V4L2_MODES,
    supports_mode,
    validate_mode_request,
)


_LOCK = threading.RLock()
_ADVISORY_HELD: dict[pathlib.Path, tuple[Any, int, Any]] = {}
_ADVISORY_CHANGED = threading.Condition(_LOCK)
_SOURCE_TO_RUNTIME = {
    "auto": "sim",          # safe placeholder until a capability probe chooses a real source
    "hsb": "roce",
    "usb": "v4l2",
    "v4l2": "v4l2",
    "synthetic": "sim",
    "roce": "roce",
    "sim": "sim",
}
_SOURCE_PREFERENCES = frozenset({"auto", "hsb", "v4l2", "synthetic"})
_LEGACY_FAMILY_KEYS = {
    "IGX Thor T7000": "igx-thor-t7000",
    "IGX Thor Mini": "igx-thor-t5000",
    "DGX Spark": "dgx-spark",
}


def device_operation_keys(host: dict[str, Any]) -> list[str]:
    """Return transition-safe logical and physical lock identities for one target."""
    device_uuid = str(host.get("device_uuid") or "")
    if not device_uuid:
        raise ValidationError("registered target has no immutable device UUID")
    keys = ["device-uuid:" + device_uuid]
    fingerprint = str(host.get("target_fingerprint_sha256") or "")
    if re.fullmatch(r"[0-9a-f]{64}", fingerprint):
        keys.append("target-fingerprint:" + fingerprint)
    return keys


class RegistryFileLock:
    """Crash-releasing advisory lock shared by labctl and the dashboard process."""

    def __init__(self, registry_path: pathlib.Path, *, timeout: float = 10.0,
                 poll_interval: float = 0.05):
        self.path = registry_path.with_name(registry_path.name + ".lock")
        self.timeout = timeout
        self.poll_interval = poll_interval
        self._stream: Any = None

    def __enter__(self) -> "RegistryFileLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stream = self.path.open("a+b")
        try:
            self.path.chmod(0o600)
        except OSError:
            pass
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"\0")
            stream.flush()
        deadline = time.monotonic() + self.timeout
        while not DeviceOperationLease._try_lock(stream):
            if time.monotonic() >= deadline:
                stream.close()
                raise ValidationError(f"timed out waiting for registry lock {self.path}")
            time.sleep(self.poll_interval)
        stream.seek(0)
        stream.truncate()
        stream.write((json.dumps({"pid": os.getpid(), "acquired_at": time.time()}, sort_keys=True)
                      + "\n").encode("utf-8"))
        stream.flush()
        self._stream = stream
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._stream is not None:
            with contextlib.suppress(OSError):
                DeviceOperationLease._unlock(self._stream)
            self._stream.close()
            self._stream = None


class DeviceOperationLease:
    """Cross-process lease preventing target maintenance during a benchmark capture.

    Keys are stable logical device UUIDs. The filenames are hashes so the private registry's
    labels/addresses never leak through directory listings. OS advisory locks release on normal
    exit and process death, avoiding a manual stale-lock recovery step after a killed dashboard.
    """

    def __init__(self, registry_path: pathlib.Path, device_keys: list[str] | tuple[str, ...],
                 *, timeout: float = 0.25, owner_token: Any = None):
        keys = sorted({str(key) for key in device_keys if str(key)})
        if not keys:
            raise ValidationError("target operation lease requires a registered device identity")
        # Coordinate every checkout/custom registry owned by this controller user. A registry-
        # adjacent lock cannot stop two dashboards using different registry files from touching
        # the same fingerprint-bound target. The system temp directory is user-scoped on macOS
        # and Windows; the numeric uid scopes the shared /tmp case on Linux.
        owner_scope = (str(os.getuid()) if hasattr(os, "getuid") else
                       hashlib.sha256(str(pathlib.Path.home()).encode("utf-8")).hexdigest()[:16])
        root = pathlib.Path(tempfile.gettempdir()) / (
            "determinism-lab-operation-locks-v1-" + owner_scope
        )
        root.mkdir(parents=True, exist_ok=True)
        if root.is_symlink() or not root.is_dir():
            raise ValidationError(f"operation lease root is not a private directory: {root}")
        if hasattr(os, "getuid") and root.stat().st_uid != os.getuid():
            raise ValidationError(f"operation lease root is owned by another user: {root}")
        try:
            root.chmod(0o700)
        except OSError:
            pass
        self._paths = [root / (hashlib.sha256(key.encode("utf-8")).hexdigest() + ".lock")
                       for key in keys]
        self._timeout = timeout
        self._owner_token = (owner_token if owner_token is not None
                             else (os.getpid(), threading.get_ident()))
        self._held: list[pathlib.Path] = []

    @staticmethod
    def _try_lock(stream: Any) -> bool:
        if os.name == "nt":
            import msvcrt
            try:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                return False
        import fcntl
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    @staticmethod
    def _unlock(stream: Any) -> None:
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

    def __enter__(self) -> "DeviceOperationLease":
        try:
            with _ADVISORY_CHANGED:
                for path in self._paths:
                    deadline = time.monotonic() + self._timeout
                    while True:
                        current = _ADVISORY_HELD.get(path)
                        if current is not None:
                            stream, count, owner = current
                            if owner == self._owner_token:
                                _ADVISORY_HELD[path] = (stream, count + 1, owner)
                                self._held.append(path)
                                break
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise TimeoutError(str(path))
                            _ADVISORY_CHANGED.wait(min(remaining, 0.05))
                            continue
                        path.parent.mkdir(parents=True, exist_ok=True)
                        stream = path.open("a+b")
                        try:
                            path.chmod(0o600)
                        except OSError:
                            pass
                        # Windows byte-range locking requires the byte to exist.
                        stream.seek(0, os.SEEK_END)
                        if stream.tell() == 0:
                            stream.write(b"\0")
                            stream.flush()
                        if not self._try_lock(stream):
                            stream.close()
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise TimeoutError(str(path))
                            _ADVISORY_CHANGED.wait(min(remaining, 0.05))
                            continue
                        stream.seek(0)
                        stream.truncate()
                        stream.write((json.dumps({
                            "pid": os.getpid(), "acquired_at": time.time()
                        }) + "\n").encode("utf-8"))
                        stream.flush()
                        _ADVISORY_HELD[path] = (stream, 1, self._owner_token)
                        self._held.append(path)
                        break
        except Exception:
            self.__exit__(None, None, None)
            raise ValidationError(
                "device is reserved by another dashboard or labctl operation; wait for the "
                "benchmark/maintenance command to finish"
            )
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        with _ADVISORY_CHANGED:
            for path in reversed(self._held):
                current = _ADVISORY_HELD.get(path)
                if current is None:
                    continue
                stream, count, owner = current
                if count > 1:
                    _ADVISORY_HELD[path] = (stream, count - 1, owner)
                else:
                    with contextlib.suppress(OSError):
                        self._unlock(stream)
                    stream.close()
                    _ADVISORY_HELD.pop(path, None)
            self._held.clear()
            _ADVISORY_CHANGED.notify_all()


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
        return self._normalize_hosts(load_json(self.path, []))

    def _normalize_hosts(self, data: Any) -> tuple[list[dict[str, Any]], bool]:
        """Validate a complete candidate registry generation before it can be committed."""
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise ValidationError(f"{self.path} must contain a JSON array of host objects")
        hosts: list[dict[str, Any]] = []
        migrated = False
        host_ids: set[int] = set()
        device_uuids: set[str] = set()
        target_fingerprints: set[str] = set()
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

            fingerprint = host.get("target_fingerprint_sha256")
            if fingerprint not in (None, "") and not re.fullmatch(
                    r"[0-9a-f]{64}", str(fingerprint)):
                raise ValidationError(
                    f"registry row {index} target_fingerprint_sha256 must be 64 lowercase hex"
                )
            if fingerprint not in (None, ""):
                fingerprint = str(fingerprint)
                if fingerprint in target_fingerprints:
                    raise ValidationError(
                        "registry contains duplicate target_fingerprint_sha256; one physical "
                        "device cannot have multiple logical host identities"
                    )
                target_fingerprints.add(fingerprint)

            video_fingerprint = host.get("video_endpoint_fingerprint_sha256")
            if video_fingerprint not in (None, "") and not re.fullmatch(
                    r"[0-9a-f]{64}", str(video_fingerprint)):
                raise ValidationError(
                    f"registry row {index} video_endpoint_fingerprint_sha256 must be 64 "
                    "lowercase hex"
                )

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
            source_preference = host.get("source_preference")
            if source_preference in (None, ""):
                # Older registries recorded only the currently selected runtime source. Preserve
                # the old re-probe behaviour rather than guessing that an auto-selected source
                # was explicit user intent.
                host["source_preference"] = "auto"
                migrated = True
            else:
                if source_preference == "usb":
                    source_preference = "v4l2"
                    host["source_preference"] = source_preference
                    migrated = True
                if source_preference not in _SOURCE_PREFERENCES:
                    raise ValidationError(
                        f"registry row {index} has unsupported source_preference "
                        f"{source_preference!r}"
                    )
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
        normalized, _migrated = self._normalize_hosts([dict(host) for host in hosts])
        # Validation may canonicalize a legacy synonym. Commit that reviewed representation, not
        # the pre-validation object supplied by a callback.
        hosts[:] = normalized
        if self.path.is_file():
            backup = self.path.with_name(self.path.name + ".bak")
            shutil.copy2(self.path, backup)
            try:
                backup.chmod(0o600)
            except OSError:
                pass
        atomic_write_json(self.path, hosts)
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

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
        alias, name, family, source = self._validated_new_fields(
            alias=alias, name=name, family=family, source=source)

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
                "source_preference": "v4l2" if source == "usb" else source,
                "setup_complete": False,
                "readiness": {},
            }
            hosts.append(entry)
            return entry
        with DeviceOperationLease(
                self.path, ["unregistered-target:" + alias.casefold()], timeout=0.25):
            return self._mutate(mutate)

    @staticmethod
    def _validated_new_fields(*, alias: str, name: str, family: str,
                              source: str) -> tuple[str, str, str, str]:
        alias = validate_ssh_target(alias)
        if not isinstance(name, str):
            raise ValidationError("host name must be a string")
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
            raise ValidationError("source must be auto, hsb, v4l2, usb, or synthetic")
        return alias, name, family, source

    def preview_add(self, *, alias: str, name: str, family: str = "",
                    source: str = "auto") -> dict[str, Any]:
        alias, name, family, source = self._validated_new_fields(
            alias=alias, name=name, family=family, source=source)
        hosts = self.list()
        if any(str(host.get("alias", "")).casefold() == alias.casefold() for host in hosts):
            raise ValidationError(f"SSH target {alias!r} is already registered")
        return {
            "status": "dry_run", "alias": alias, "name": name,
            "family": "" if family in {"auto", "unknown"} else family,
            "source": _SOURCE_TO_RUNTIME[source],
            "source_preference": "v4l2" if source == "usb" else source,
            "applied": False,
        }

    def remove(self, identifier: str) -> dict[str, Any]:
        current = self.resolve(identifier)
        expected_uuid = str(current["device_uuid"])

        def mutate(hosts: list[dict[str, Any]]) -> dict[str, Any]:
            # Resolve the immutable identity captured before the lease. A recycled host_id/name
            # must never make this operation remove a replacement row it did not lock.
            match = self.resolve(expected_uuid, hosts=hosts)
            remaining = [host for host in hosts if host is not match]
            hosts[:] = remaining
            return match
        with DeviceOperationLease(self.path, device_operation_keys(current), timeout=0.25):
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
        current = self.resolve(identifier)
        expected_uuid = str(current["device_uuid"])

        def mutate(hosts: list[dict[str, Any]]) -> dict[str, Any]:
            host = self.resolve(expected_uuid, hosts=hosts)
            host.update(fields)
            return host
        with DeviceOperationLease(self.path, device_operation_keys(current), timeout=0.25):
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
        current = self.resolve(identifier)
        expected_uuid = str(current["device_uuid"])

        def mutate(hosts: list[dict[str, Any]]) -> dict[str, Any]:
            host = self.resolve(expected_uuid, hosts=hosts)
            readiness = dict(host.get("readiness") or {})
            setup_complete = callback(readiness)
            host["readiness"] = readiness
            if setup_complete is not None:
                host["setup_complete"] = setup_complete
            return host
        with DeviceOperationLease(self.path, device_operation_keys(current), timeout=0.25):
            return self._mutate(mutate)

    def set_probe(self, identifier: str, probe: dict[str, Any]) -> dict[str, Any]:
        selected = probe.get("selected_source")
        if selected not in _SOURCE_TO_RUNTIME:
            raise ValidationError(f"probe selected an unsupported source {selected!r}")
        requested = probe.get("requested_source", "auto")
        if requested not in _SOURCE_PREFERENCES:
            raise ValidationError(f"probe requested an unsupported source {requested!r}")
        hsb = dict(probe.get("hsb") or {})
        usb = dict(probe.get("usb") or {})
        hsb_status = str(hsb.get("status") or "probe_failed")
        usb_status = str(usb.get("status") or "probe_failed")
        skipped = "not_probed_by_request"
        if requested == "auto":
            if hsb_status not in {"detected", "not_detected"}:
                raise ValidationError(
                    f"HSB capability probe is {hsb_status}; refusing an unproven fallback"
                )
            if hsb_status != "detected" and usb_status not in {
                "detected", "not_detected", "probe_unavailable",
            }:
                raise ValidationError(
                    f"USB capability probe is {usb_status}; refusing an unproven fallback"
                )
            expected_selected = (
                "hsb" if hsb_status == "detected"
                else "v4l2" if usb_status == "detected" else "synthetic"
            )
        elif requested == "hsb":
            if hsb_status != "detected" or usb_status != skipped:
                raise ValidationError(
                    "explicit HSB probe requires detected HSB evidence and no V4L2 probe"
                )
            expected_selected = "hsb"
        elif requested == "v4l2":
            if usb_status != "detected" or hsb_status != skipped:
                raise ValidationError(
                    "explicit V4L2 probe requires detected V4L2 evidence and no HSB probe"
                )
            expected_selected = "v4l2"
        else:
            if hsb_status != skipped or usb_status != skipped:
                raise ValidationError(
                    "synthetic selection must not carry physical-source probe evidence"
                )
            expected_selected = "synthetic"
        if selected != expected_selected:
            raise ValidationError(
                f"probe selected {selected!r}, but validated evidence requires "
                f"{expected_selected!r}"
            )
        video_device = usb.get("device")
        if usb_status == "detected" and not re.fullmatch(
                r"/dev/video[0-9]+", str(video_device or "")):
            raise ValidationError("detected USB source has no canonical /dev/videoN device")
        v4l2_evidence: dict[str, Any] = {}
        if usb_status == "detected":
            try:
                configured_mode = validate_mode_request(dict(usb.get("configured_mode") or {}))
            except ValueError as exc:
                raise ValidationError(
                    f"detected USB source has invalid configured-mode evidence: {exc}"
                ) from exc
            raw_modes = usb.get("modes")
            if (not isinstance(raw_modes, list) or not raw_modes
                    or len(raw_modes) > MAX_V4L2_MODES):
                raise ValidationError("detected USB source has an invalid bounded mode list")
            parsed_modes: list[tuple[str, int, int, float]] = []
            for mode in raw_modes:
                if not isinstance(mode, dict) or set(mode) != {
                        "fourcc", "width", "height", "fps"}:
                    raise ValidationError("detected USB source has a malformed mode entry")
                fourcc = mode.get("fourcc")
                width = mode.get("width")
                height = mode.get("height")
                fps = mode.get("fps")
                if (not isinstance(fourcc, str)
                        or not re.fullmatch(r"[A-Za-z0-9]{1,4}", fourcc)
                        or type(width) is not int or not 32 <= width <= 7680
                        or type(height) is not int or not 32 <= height <= 4320
                        or isinstance(fps, bool) or not isinstance(fps, (int, float))
                        or not 0 < float(fps) <= 1000):
                    raise ValidationError("detected USB source has a malformed mode entry")
                parsed_modes.append((fourcc, width, height, float(fps)))
            if len(parsed_modes) != len(set(parsed_modes)):
                raise ValidationError("detected USB source has duplicate mode evidence")
            capture_devices = usb.get("capture_devices")
            if (not isinstance(capture_devices, list) or not capture_devices
                    or len(capture_devices) > MAX_V4L2_DEVICES
                    or any(not isinstance(device, str)
                           or not re.fullmatch(r"/dev/video[0-9]+", device)
                           for device in capture_devices)
                    or len(capture_devices) != len(set(capture_devices))
                    or video_device not in capture_devices):
                raise ValidationError("detected USB source has invalid capture-node evidence")
            enumerated_devices = usb.get("enumerated_devices")
            if (not isinstance(enumerated_devices, list) or not enumerated_devices
                    or len(enumerated_devices) > MAX_V4L2_DEVICES
                    or any(not isinstance(device, str)
                           or not re.fullmatch(r"/dev/video[0-9]+", device)
                           for device in enumerated_devices)
                    or len(enumerated_devices) != len(set(enumerated_devices))
                    or not set(capture_devices).issubset(enumerated_devices)):
                raise ValidationError("detected USB source has invalid enumerated-node evidence")
            requested_device = usb.get("requested_device")
            requested_device_origin = usb.get("requested_device_origin")
            if (not isinstance(requested_device, str)
                    or not re.fullmatch(r"/dev/video[0-9]+", requested_device)
                    or requested_device_origin not in {"default", "saved", "explicit"}
                    or type(usb.get("device_reconciled")) is not bool
                    or usb["device_reconciled"] != (requested_device != video_device)
                    or (requested_device_origin == "explicit"
                        and requested_device != video_device)
                    or configured_mode.get("device") != video_device):
                raise ValidationError("detected USB source mode/device evidence is inconsistent")
            supported = usb.get("configured_mode_supported")
            if type(supported) is not bool \
                    or supported != supports_mode(parsed_modes, configured_mode):
                raise ValidationError("detected USB configured-mode verdict is inconsistent")
            enumeration_bytes = usb.get("enumeration_bytes")
            enumeration_sha256 = usb.get("enumeration_sha256")
            if (type(enumeration_bytes) is not int
                    or not 1 <= enumeration_bytes <= MAX_V4L2_ENUMERATION_BYTES
                    or not isinstance(enumeration_sha256, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", enumeration_sha256)
                    or usb.get("enumeration_complete") is not True):
                raise ValidationError("detected USB enumeration envelope is invalid")
            v4l2_evidence = {
                "configured_mode": configured_mode,
                "configured_mode_supported": supported,
                "modes": [dict(mode) for mode in raw_modes],
                "enumerated_devices": list(enumerated_devices),
                "capture_devices": list(capture_devices),
                "enumeration_bytes": enumeration_bytes,
                "enumeration_sha256": enumeration_sha256,
                "enumeration_complete": True,
            }
            endpoint_fingerprint = usb.get("endpoint_fingerprint_sha256")
            if not isinstance(endpoint_fingerprint, str) or not re.fullmatch(
                    r"[0-9a-f]{64}", endpoint_fingerprint):
                raise ValidationError(
                    "detected USB source has no valid privacy-safe endpoint fingerprint"
                )
            v4l2_evidence["endpoint_fingerprint_sha256"] = endpoint_fingerprint
            if selected == "v4l2" and not supported:
                raise ValidationError(
                    "selected V4L2 source does not enumerate the exact configured mode"
                )
        source = _SOURCE_TO_RUNTIME[selected]
        capabilities = dict(probe.get("capabilities") or {})
        hsb_ip = hsb.get("ip")
        sensor_number = hsb.get("sensor_number")
        if hsb_status == "detected" and hsb_ip is None:
            raise ValidationError("detected HSB source has no IPv4 identity")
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
        current = self.resolve(identifier)
        expected_uuid = str(current["device_uuid"])

        def mutate(hosts: list[dict[str, Any]]) -> dict[str, Any]:
            current = self.resolve(expected_uuid, hosts=hosts)
            readiness = dict(current.get("readiness") or {})
            previous_sources = dict(readiness.get("source_evidence") or {})
            hsb_evidence = {
                "detection_status": hsb_status,
                **({"bridge_address": hsb_ip, "camera_port": sensor_number}
                   if hsb_status == "detected" else {}),
                "smoke_status": (
                    "not_tested" if hsb_status == "detected" else "unavailable"
                ),
                "validation": {
                    "status": ("not_tested" if hsb_status == "detected" else "unavailable"),
                    "policy": PHYSICAL_SOURCE_POLICY,
                },
            }
            v4l2_source_evidence = {
                "detection_status": usb_status,
                **v4l2_evidence,
                "smoke_status": (
                    "not_tested" if usb_status == "detected" else "unavailable"
                ),
                "validation": {
                    "status": ("not_tested" if usb_status == "detected" else "unavailable"),
                    "policy": PHYSICAL_SOURCE_POLICY,
                },
            }

            def probe_contract(value: Any) -> dict[str, Any]:
                value = dict(value) if isinstance(value, dict) else {}
                value.pop("smoke_status", None)
                value.pop("validation", None)
                return value

            new_physical = {"hsb": hsb_evidence, "v4l2": v4l2_source_evidence}
            source_evidence = dict(previous_sources)
            for name, value in new_physical.items():
                previous = previous_sources.get(name)
                previous = dict(previous) if isinstance(previous, dict) else {}
                status = hsb_status if name == "hsb" else usb_status
                if status == skipped:
                    # An explicit source request is also an authorization boundary. Do not erase
                    # or reinterpret evidence for a peripheral that was intentionally untouched.
                    if not previous:
                        source_evidence[name] = {
                            "detection_status": skipped,
                            "smoke_status": "not_tested",
                            "validation": {
                                "status": "not_tested", "policy": PHYSICAL_SOURCE_POLICY,
                            },
                        }
                    continue
                source_facts_changed = (
                    probe_contract(previous) != probe_contract(value)
                )
                if not source_facts_changed:
                    if isinstance(previous.get("smoke_status"), str):
                        value["smoke_status"] = previous["smoke_status"]
                    if isinstance(previous.get("validation"), dict):
                        value["validation"] = dict(previous["validation"])
                else:
                    previous_validation = previous.get("validation")
                    if (isinstance(previous_validation, dict)
                            and previous_validation.get("status") in {"ready", "stale"}):
                        value["validation"] = dict(previous_validation)
                        if value["validation"].get("status") == "ready":
                            value["validation"].update({
                                "status": "stale",
                                "stale_reason": (
                                    f"{name} detection or configured mode changed; "
                                    "run both physical baselines again"
                                ),
                            })
                source_evidence[name] = value

            synthetic_evidence = previous_sources.get("synthetic")
            synthetic_evidence = (
                dict(synthetic_evidence)
                if isinstance(synthetic_evidence, dict)
                else {"smoke_status": "not_tested"}
            )
            source_evidence.update({
                "selected": probe["selected_source"],
                "synthetic": synthetic_evidence,
            })
            readiness.update({
                "connectivity": "ready",
                "source_probe": "completed",
                "selected_source": probe["selected_source"],
                "source_evidence": source_evidence,
                "rt_kernel": bool(capabilities.get("rt_kernel")),
            })
            readiness["qualification_scope"] = derive_qualification_scope(readiness)
            readiness["validated_sources"] = current_validated_sources(readiness)
            current.update({
                "source": source,
                "source_preference": requested,
                "capabilities": capabilities,
                "last_probe": probe.get("probed_at"),
                "readiness": readiness,
            })
            if hsb_ip:
                current["hsb_ip"] = hsb_ip
            if sensor_number is not None:
                current["expander"] = sensor_number
            if video_device:
                current["video_device"] = video_device
            if video_device and v4l2_evidence.get("configured_mode_supported") is True:
                configured = v4l2_evidence["configured_mode"]
                current.update({
                    "video_format": configured["fourcc"],
                    "video_width": configured["width"],
                    "video_height": configured["height"],
                    "video_fps": configured["fps"],
                    "video_endpoint_fingerprint_sha256": v4l2_evidence[
                        "endpoint_fingerprint_sha256"
                    ],
                })
            return current
        with DeviceOperationLease(self.path, device_operation_keys(current), timeout=0.25):
            return self._mutate(mutate)
