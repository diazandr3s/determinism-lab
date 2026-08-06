"""Single compatibility adapter for dashboard HTTP APIs."""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import pathlib
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from typing import Any

from .errors import LabctlError
from .request_schema import (
    BENCHMARK_REPEATS_RANGE,
    BENCHMARK_SAMPLES_RANGE,
    BENCHMARK_STATUS_SCHEMA,
    validate_benchmark_counts,
    validate_benchmark_label,
    validate_benchmark_wait,
)


_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_RESULT_BUNDLE_V1 = "determinism-lab/result-bundle/v1"
_RESULT_BUNDLE_V2 = "determinism-lab/result-bundle/v2"


def _result_bundle_layout(
    infos: list[zipfile.ZipInfo],
) -> tuple[str, dict[str, str]]:
    """Validate member paths and map logical bundle names to physical ZIP names.

    The empty returned root identifies the legacy flat v1 layout. A non-empty root identifies a
    candidate wrapped v2 layout; callers still validate the manifest schema against that layout.
    Keeping this resolver independent from checksum verification lets read-only bundle analysis
    use exactly the same path and layout contract as downloads.
    """
    if not infos or len(infos) > 100_000:
        raise LabctlError("result bundle has an invalid entry count")
    names = [info.filename for info in infos]
    if len(names) != len(set(names)):
        raise LabctlError("result bundle contains duplicate paths")
    for info in infos:
        path = pathlib.PurePosixPath(info.filename)
        if (not info.filename or "\\" in info.filename or path.is_absolute()
                or ".." in path.parts or info.is_dir()
                or path.as_posix() != info.filename):
            raise LabctlError(f"result bundle contains unsafe path {info.filename!r}")

    if "manifest.json" in names:
        if any(
            len(pathlib.PurePosixPath(name).parts) == 2
            and pathlib.PurePosixPath(name).parts[1] == "manifest.json"
            for name in names
        ):
            raise LabctlError("result bundle mixes flat and wrapped archive layouts")
        return "", {name: name for name in names}

    manifest_candidates = [
        info.filename for info in infos
        if len(pathlib.PurePosixPath(info.filename).parts) == 2
        and pathlib.PurePosixPath(info.filename).parts[1] == "manifest.json"
    ]
    if len(manifest_candidates) != 1:
        raise LabctlError(
            "result bundle must contain one manifest at the archive root or "
            "inside one top-level directory"
        )
    archive_root = pathlib.PurePosixPath(manifest_candidates[0]).parts[0]
    logical_names = {}
    for name in names:
        parts = pathlib.PurePosixPath(name).parts
        if len(parts) < 2 or parts[0] != archive_root:
            raise LabctlError(
                "result bundle v2 members do not share one top-level directory"
            )
        logical = pathlib.PurePosixPath(*parts[1:]).as_posix()
        if logical in logical_names:
            raise LabctlError("result bundle contains duplicate logical paths")
        logical_names[logical] = name
    return archive_root, logical_names


class _DashboardHTTPError(LabctlError):
    """HTTP failure whose status can drive narrowly scoped compatibility behavior."""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


def validate_benchmark_registration(repeats: int, samples: int) -> tuple[int, int]:
    """Return one registration contract shared by preview and dashboard submission."""
    try:
        return validate_benchmark_counts(repeats, samples)
    except ValueError as exc:
        raise LabctlError(str(exc)) from exc


class DashboardClient:
    """Talk to both the legacy local API and token-protected field-ready servers."""

    def __init__(self, base_url: str, token: str | None = None, timeout: int = 15):
        self.base_url = base_url.rstrip("/")
        parsed = urllib.parse.urlparse(self.base_url)
        if parsed.scheme != "http" or not parsed.netloc:
            raise LabctlError("dashboard URL must be an HTTP loopback origin")
        try:
            port = parsed.port
        except ValueError as exc:
            raise LabctlError(f"dashboard URL has an invalid port: {exc}") from exc
        if parsed.username is not None or parsed.password is not None:
            raise LabctlError("dashboard URL must not contain user information")
        if parsed.fragment or parsed.query or parsed.path not in {"", "/"}:
            raise LabctlError("dashboard URL must be a loopback origin without path/query/fragment")
        if (parsed.hostname or "").lower() not in {"localhost", "127.0.0.1"}:
            raise LabctlError(
                "dashboard URL must use localhost or 127.0.0.1 so session tokens stay local"
            )
        if port is not None and not 1 <= port <= 65535:
            raise LabctlError("dashboard URL port must be between 1 and 65535")
        self.token = token
        self.timeout = timeout
        self._bootstrapped = token is not None

    def _bootstrap(self) -> None:
        if self._bootstrapped:
            return
        self._bootstrapped = True
        # New servers may expose a JSON bootstrap route.  Older ones return 404, in which case
        # inspect the page for a meta token; legacy servers need neither.
        for path in ("/api/session", "/"):
            try:
                req = urllib.request.Request(self.base_url + path)
                with urllib.request.urlopen(req, timeout=self.timeout) as response:
                    body = response.read(1_000_000)
                    header_token = response.headers.get("X-Determinism-Lab-Token")
                    if header_token:
                        self.token = header_token
                        return
                    ctype = response.headers.get_content_type()
                    if ctype == "application/json":
                        payload = json.loads(body or b"{}")
                        candidate = payload.get("token") or payload.get("session_token")
                        if candidate:
                            self.token = str(candidate)
                            return
                    text = body.decode("utf-8", "replace")
                    match = re.search(
                        r'<meta\s+name=["\'](?:determinism-token|determinism-lab-token|csrf-token)["\']\s+'
                        r'content=["\']([^"\']+)',
                        text,
                        re.IGNORECASE,
                    )
                    if match:
                        self.token = match.group(1)
                        return
            except (OSError, urllib.error.HTTPError, json.JSONDecodeError):
                continue

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        accepted: tuple[int, ...] = (200,),
        max_bytes: int | None = None,
    ) -> tuple[bytes, str]:
        if method != "GET":
            self._bootstrap()
        data = None if payload is None else json.dumps(payload).encode()
        headers = {"Accept": "application/json, application/zip, text/csv"}
        if data is not None:
            headers["Content-Type"] = "application/json"
            headers["Origin"] = self.base_url
        if self.token:
            headers["X-Determinism-Token"] = self.token
            # Sent during the migration window for older field branches. The canonical header is
            # X-Determinism-Token; these can be removed after those branches are retired.
            headers["X-Determinism-Lab-Token"] = self.token
            headers["X-CSRF-Token"] = self.token
        request = urllib.request.Request(
            self.base_url + path, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read() if max_bytes is None else response.read(max_bytes + 1)
                if max_bytes is not None and len(body) > max_bytes:
                    raise LabctlError(
                        f"dashboard API {path} exceeded its {max_bytes}-byte response limit"
                    )
                if response.status not in accepted:
                    raise LabctlError(f"dashboard returned HTTP {response.status}")
                return body, response.headers.get_content_type()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:1000]
            raise _DashboardHTTPError(
                f"dashboard API {path} returned HTTP {exc.code}: {detail}", exc.code
            ) from exc
        except OSError as exc:
            raise LabctlError(
                f"cannot reach dashboard at {self.base_url}: {exc}; run `labctl dashboard` first"
            ) from exc

    def post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        body, _ = self.request("POST", path, payload)
        try:
            result = json.loads(body or b"{}")
        except json.JSONDecodeError as exc:
            raise LabctlError(f"dashboard returned invalid JSON from {path}") from exc
        if isinstance(result, dict) and result.get("ok") is False:
            raise LabctlError(str(result.get("error") or "dashboard operation failed"))
        return result

    def benchmark_register(
        self, host_id: int, config: dict[str, Any], label: str, repeats: int, samples: int
    ) -> dict[str, Any]:
        repeats, samples = validate_benchmark_registration(repeats, samples)
        try:
            label = validate_benchmark_label(label)
        except ValueError as exc:
            raise LabctlError(str(exc)) from exc
        return self.post_json("/benchmark", {
            "action": "register",
            "host_id": host_id,
            "config": config,
            "label": label,
            "repeats": repeats,
            "samples": samples,
        })

    def benchmark_run(self, host_id: int | None, experiment_ids: list[int] | None) -> dict[str, Any]:
        if host_id is not None and experiment_ids is not None:
            raise LabctlError(
                "the dashboard API cannot safely combine a host filter with experiment IDs; "
                "use either --host or --experiment-id, not both"
            )
        if host_id is None:
            payload: dict[str, Any] = {"action": "run_all"}
            if experiment_ids is not None:
                payload["exp_ids"] = experiment_ids
        else:
            payload = {"action": "run", "host_id": host_id}
        return self.post_json("/benchmark", payload)

    def benchmark_validate_source(self, host_id: int, experiment_ids: list[int],
                                  *, apply: bool) -> dict[str, Any]:
        if (type(host_id) is not int or not 1 <= host_id <= 255
                or not isinstance(experiment_ids, list) or len(experiment_ids) != 2
                or any(type(value) is not int or value <= 0 for value in experiment_ids)
                or len(set(experiment_ids)) != 2 or type(apply) is not bool):
            raise LabctlError(
                "physical source validation requires one host, two distinct experiment IDs, "
                "and a boolean apply decision")
        return self.post_json("/benchmark", {
            "action": "validate_source",
            "host_id": host_id,
            "exp_ids": list(experiment_ids),
            "apply": apply,
        })

    @staticmethod
    def _validate_status_payload(
        value: Any, requested_host_id: int | None,
    ) -> dict[str, Any]:
        if not isinstance(value, dict) or value.get("ok") is not True:
            error = value.get("error") if isinstance(value, dict) else None
            raise LabctlError(str(error or "dashboard returned an invalid benchmark status"))
        if value.get("schema") != BENCHMARK_STATUS_SCHEMA:
            raise LabctlError("dashboard benchmark status schema is unsupported")
        if value.get("host_id") != requested_host_id:
            raise LabctlError("dashboard benchmark status host scope does not match the request")
        if not isinstance(value.get("active"), bool):
            raise LabctlError("dashboard benchmark status active field is invalid")
        phase = value.get("phase")
        if not isinstance(phase, str) or not phase or len(phase) > 64:
            raise LabctlError("dashboard benchmark status phase is invalid")

        run = value.get("run")
        if run is not None:
            if not isinstance(run, dict) or run.get("active") != value["active"]:
                raise LabctlError("dashboard benchmark run status is invalid")
            if run.get("phase") != phase:
                raise LabctlError("dashboard benchmark phase fields disagree")
            current_host = run.get("current_host_id")
            if (current_host is not None
                    and (type(current_host) is not int or not 1 <= current_host <= 255)):
                raise LabctlError("dashboard benchmark current host is invalid")
            for field in (
                "repeat", "total_points", "completed_points", "scope_completed_points",
                "captured", "target",
            ):
                if type(run.get(field)) is not int or run[field] < 0:
                    raise LabctlError(f"dashboard benchmark {field} is invalid")
            if (not isinstance(run.get("point"), str) or len(run["point"]) > 256
                    or not isinstance(run.get("message"), str) or len(run["message"]) > 512):
                raise LabctlError("dashboard benchmark status text is invalid")
            started_at = run.get("started_at")
            if (started_at is not None
                    and (isinstance(started_at, bool)
                         or not isinstance(started_at, (int, float))
                         or not math.isfinite(started_at) or started_at < 0)):
                raise LabctlError("dashboard benchmark start time is invalid")
        elif value["active"] or phase != "idle":
            raise LabctlError("dashboard benchmark status has no run details")

        for section, fields in (
            ("queue", ("experiments", "planned_points")),
            ("results", ("total", "comparison-grade", "experimental", "invalid",
                         "unknown", "aborted", "legacy_unverified")),
        ):
            payload = value.get(section)
            if not isinstance(payload, dict):
                raise LabctlError(f"dashboard benchmark {section} status is invalid")
            for field in fields:
                if type(payload.get(field)) is not int or payload[field] < 0:
                    raise LabctlError(
                        f"dashboard benchmark {section}.{field} is invalid"
                    )
        return value

    def benchmark_status(self, host_id: int | None = None) -> dict[str, Any]:
        if (host_id is not None
                and (type(host_id) is not int or not 1 <= host_id <= 255)):
            raise LabctlError("host_id must be an integer between 1 and 255")
        query = "" if host_id is None else "?" + urllib.parse.urlencode({"host_id": host_id})
        body, _ = self.request(
            "GET", "/api/benchmark/status" + query, max_bytes=64 * 1024
        )
        try:
            value = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LabctlError("dashboard returned invalid benchmark status JSON") from exc
        return self._validate_status_payload(value, host_id)

    def benchmark_wait(
        self, host_id: int | None = None, *, timeout: float, poll: float,
    ) -> dict[str, Any]:
        try:
            timeout, poll = validate_benchmark_wait(timeout, poll)
        except ValueError as exc:
            raise LabctlError(str(exc)) from exc
        deadline = time.monotonic() + timeout
        while True:
            status = self.benchmark_status(host_id)
            if not status["active"]:
                if status["phase"] in {"failed", "stopped"}:
                    message = ((status.get("run") or {}).get("message") or "no detail")
                    raise LabctlError(
                        f"benchmark ended in {status['phase']} phase: {message}"
                    )
                return status
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                run = status.get("run") or {}
                point = run.get("point") or "unknown point"
                progress = f"{run.get('captured', 0)}/{run.get('target', 0)}"
                raise LabctlError(
                    f"benchmark wait timed out after {timeout:g} seconds; "
                    f"phase={status['phase']}, point={point}, progress={progress}"
                )
            time.sleep(min(poll, remaining))

    def benchmark_graphics(self, host_id: int, enabled: bool) -> dict[str, Any]:
        """Set the measured host's desktop state through the serialized dashboard control path."""
        if isinstance(host_id, bool) or not isinstance(host_id, int) or not 1 <= host_id <= 255:
            raise LabctlError("host_id must be an integer between 1 and 255")
        if not isinstance(enabled, bool):
            raise LabctlError("enabled must be a boolean")
        return self.post_json("/control", {
            "action": "graphics",
            "host_id": host_id,
            "enabled": enabled,
        })

    @staticmethod
    def _verify_bundle(body: bytes) -> None:
        try:
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                infos = archive.infolist()
                # v1 bundles were flat at the ZIP root. v2 wraps every file in exactly one
                # directory so extraction cannot scatter files into the caller's working tree.
                # Resolve physical ZIP names to logical bundle-root-relative names before
                # interpreting either schema; never guess around a mixed or multi-root layout.
                archive_root, logical_names = _result_bundle_layout(infos)
                manifest_name = logical_names["manifest.json"]

                required = {"manifest.json", "SHA256SUMS"}
                missing = sorted(required - set(logical_names))
                if missing:
                    raise LabctlError("result bundle is missing " + ", ".join(missing))
                corrupt = archive.testzip()
                if corrupt:
                    raise LabctlError(f"result bundle has corrupt ZIP data in {corrupt}")
                try:
                    manifest = json.loads(archive.read(manifest_name))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise LabctlError(f"result bundle manifest is invalid: {exc}") from exc
                schema = manifest.get("schema") if isinstance(manifest, dict) else None
                if schema not in {_RESULT_BUNDLE_V1, _RESULT_BUNDLE_V2}:
                    raise LabctlError("result bundle manifest schema is unsupported")
                if schema == _RESULT_BUNDLE_V1 and archive_root:
                    raise LabctlError("result bundle v1 must use the flat archive layout")
                if schema == _RESULT_BUNDLE_V2 and not archive_root:
                    raise LabctlError(
                        "result bundle v2 must use exactly one top-level directory"
                    )
                if schema == _RESULT_BUNDLE_V2 and manifest.get("archive_root") != archive_root:
                    raise LabctlError(
                        "result bundle v2 archive_root does not match its top-level directory"
                    )
                try:
                    checksum_lines = archive.read(
                        logical_names["SHA256SUMS"]
                    ).decode("utf-8").splitlines()
                except UnicodeDecodeError as exc:
                    raise LabctlError("result bundle SHA256SUMS is not UTF-8") from exc
                declared: dict[str, str] = {}
                for line in checksum_lines:
                    digest, separator, name = line.partition("  ")
                    checksum_path = pathlib.PurePosixPath(name)
                    if (not separator or not _SHA256_RE.fullmatch(digest)
                            or not name or "\\" in name or checksum_path.is_absolute()
                            or ".." in checksum_path.parts or checksum_path.as_posix() != name
                            or name not in logical_names or name == "SHA256SUMS"
                            or name in declared):
                        raise LabctlError(f"result bundle has invalid checksum line {line!r}")
                    declared[name] = digest
                expected_names = set(logical_names) - {"SHA256SUMS"}
                if set(declared) != expected_names:
                    absent = sorted(expected_names - set(declared))
                    raise LabctlError(
                        "result bundle checksums do not cover every entry"
                        + (": " + ", ".join(absent[:5]) if absent else "")
                    )
                for name, expected in declared.items():
                    actual = hashlib.sha256(archive.read(logical_names[name])).hexdigest()
                    if actual != expected:
                        raise LabctlError(
                            f"result bundle checksum mismatch for {name}: "
                            f"expected {expected}, got {actual}"
                        )
        except zipfile.BadZipFile as exc:
            raise LabctlError(f"result bundle is not a valid ZIP: {exc}") from exc

    @classmethod
    def _write_verified_bundle(cls, destination: pathlib.Path, body: bytes) -> pathlib.Path:
        cls._verify_bundle(body)
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd, raw = tempfile.mkstemp(
            prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
        )
        tmp = pathlib.Path(raw)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, destination)
        finally:
            tmp.unlink(missing_ok=True)
        return destination

    def export_bundle(self, destination: pathlib.Path, host_id: int | None = None) -> pathlib.Path:
        payload: dict[str, Any] = {"fmt": "bundle"}
        if host_id is not None:
            payload["host_id"] = host_id
        try:
            body, ctype = self.request("POST", "/benchmark/export", payload)
        except _DashboardHTTPError as exc:
            # Compatibility is intentionally limited to servers that do not implement the
            # authenticated export route. Authorization, validation and size failures must never
            # be downgraded to the legacy unauthenticated GET behavior.
            if exc.status not in {404, 405}:
                raise
        else:
            if not (body.startswith(b"PK\x03\x04") or ctype in {
                "application/zip", "application/x-zip-compressed"
            }):
                raise LabctlError("dashboard bundle export did not return a ZIP archive")
            return self._write_verified_bundle(destination, body)

        query = "" if host_id is None else f"&host_id={host_id}"
        # Old local-only dashboards interpreted fmt=bundle as CSV. Content type and ZIP magic
        # prevent that response from being mistaken for a provenance-complete bundle.
        for path in (
            f"/benchmark/export?fmt=bundle{query}",
            f"/benchmark/export?format=bundle{query}",
        ):
            try:
                body, ctype = self.request("GET", path)
            except LabctlError:
                continue
            if body.startswith(b"PK\x03\x04") or ctype in {"application/zip", "application/x-zip-compressed"}:
                return self._write_verified_bundle(destination, body)

        json_path = "/benchmark/export?fmt=json"
        if host_id is not None:
            json_path += f"&host_id={host_id}"
        body, _ = self.request("GET", json_path)
        try:
            results = json.loads(body)
        except json.JSONDecodeError as exc:
            raise LabctlError("legacy benchmark export was not valid JSON") from exc
        summary = (json.dumps(results, indent=2, sort_keys=True) + "\n").encode()
        exported_at = datetime.now(timezone.utc)
        archive_root = (
            "determinism-lab-result-bundle-" + exported_at.strftime("%Y%m%dT%H%M%SZ-")
            + hashlib.sha256(summary).hexdigest()[:12]
        )
        manifest = (json.dumps({
            "schema": _RESULT_BUNDLE_V2,
            "archive_root": archive_root,
            "verification": "legacy_unverified",
            "reason": "dashboard did not expose an effective-manifest bundle",
            "exported_at": exported_at.isoformat(),
            "host_id": host_id,
        }, indent=2, sort_keys=True) + "\n").encode()
        sums = (
            f"{hashlib.sha256(manifest).hexdigest()}  manifest.json\n"
            f"{hashlib.sha256(summary).hexdigest()}  summary.json\n"
        ).encode()
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(f"{archive_root}/manifest.json", manifest)
            archive.writestr(f"{archive_root}/summary.json", summary)
            archive.writestr(f"{archive_root}/SHA256SUMS", sums)
        return self._write_verified_bundle(destination, output.getvalue())
