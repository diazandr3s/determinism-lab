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
from .source_validation import (
    PHYSICAL_SOURCE_EVIDENCE_SCHEMA,
    PHYSICAL_SOURCE_POLICY,
    PHYSICAL_SOURCE_POLICY_VERSION,
    RESULT_QUALIFICATION_POLICY_VERSION,
    canonical_sha256,
    current_validated_sources,
    derive_qualification_scope,
)


_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_RESULT_BUNDLE_V1 = "determinism-lab/result-bundle/v1"
_RESULT_BUNDLE_V2 = "determinism-lab/result-bundle/v2"
_RESULT_BUNDLE_V3 = "determinism-lab/result-bundle/v3"
_RESULT_BUNDLE_V4 = "determinism-lab/result-bundle/v4"
_MAX_READINESS_MEMBER_BYTES = 4 * 1024 * 1024
_MAX_RESULT_BUNDLE_BYTES = 300 * 1024 * 1024
_MAX_RESULT_BUNDLE_MEMBER_BYTES = 64 * 1024 * 1024
_MAX_RESULT_BUNDLE_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
_MAX_LEGACY_RESULT_JSON_BYTES = 64 * 1024 * 1024
_RESULT_BUNDLE_TIMEOUT_SECONDS = 120
_BENCHMARK_RUN_PHASES = frozenset({
    "starting", "launching", "priming", "settling", "capturing", "reading",
    "collecting-logs", "done", "failed", "stopped",
})
_BENCHMARK_TERMINAL_PHASES = frozenset({"done", "failed", "stopped"})


def _result_bundle_layout(
    infos: list[zipfile.ZipInfo],
) -> tuple[str, dict[str, str]]:
    """Validate member paths and map logical bundle names to physical ZIP names.

    The empty returned root identifies the legacy flat v1 layout. A non-empty root identifies a
    candidate wrapped v2/v3 layout; callers still validate the manifest schema against it.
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
                "result bundle v2/v3 members do not share one top-level directory"
            )
        logical = pathlib.PurePosixPath(*parts[1:]).as_posix()
        if logical in logical_names:
            raise LabctlError("result bundle contains duplicate logical paths")
        logical_names[logical] = name
    return archive_root, logical_names


def _verify_readiness_bindings(
    archive: zipfile.ZipFile, logical_names: dict[str, str], manifest: dict[str, Any], *,
    multi_source: bool,
) -> None:
    """Bind exported readiness claims to the exact embedded physical evidence bytes."""
    schema_label = "v4" if multi_source else "v3"
    manifest_policy = manifest.get("qualification_policy_version")
    if (type(manifest_policy) is not int
            or manifest_policy != RESULT_QUALIFICATION_POLICY_VERSION):
        raise LabctlError(
            f"result bundle {schema_label} qualification policy version is unsupported"
        )

    # Every v3/v4 row is re-qualified under the policy named by its manifest at export time. Enforce
    # that invariant for all rows here, including failures and rows without retained raw evidence;
    # the optional tail analyzer sees only the subset with critical raw records.
    summary_name = logical_names.get("summary.json")
    if summary_name is None:
        raise LabctlError(f"result bundle {schema_label} summary member is missing")
    try:
        summary = json.loads(archive.read(summary_name))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LabctlError(f"result bundle {schema_label} summary is invalid JSON") from exc
    if not isinstance(summary, list) or any(not isinstance(row, dict) for row in summary):
        raise LabctlError(
            f"result bundle {schema_label} summary must be an array of result objects")
    if any(row.get("qualification_policy_version") != manifest_policy
           or type(row.get("qualification_policy_version")) is not int
           for row in summary):
        raise LabctlError(
            f"result bundle {schema_label} row qualification policy does not match manifest"
        )

    diagnostic_names = manifest.get("runtime_diagnostics", [])
    if (not isinstance(diagnostic_names, list)
            or any(not isinstance(name, str) or name not in logical_names
                   for name in diagnostic_names)
            or len(diagnostic_names) != len(set(diagnostic_names))):
        raise LabctlError("result bundle runtime diagnostic declarations are invalid")
    embedded_diagnostics = {
        name for name in logical_names
        if re.fullmatch(r"logs/run-[0-9a-f]{32}\.(?:log|command\.txt)", name)
    }
    if embedded_diagnostics != set(diagnostic_names):
        raise LabctlError("result bundle contains undeclared runtime diagnostics")
    referenced_diagnostics = set()
    runtime_counts = {"complete": 0, "unavailable": 0}
    for row in summary:
        evidence = row.get("runtime_log")
        if evidence is None:  # compatible with result rows captured before log preservation
            continue
        if not isinstance(evidence, dict) or evidence.get("status") not in runtime_counts:
            raise LabctlError("result bundle runtime-log row binding is invalid")
        runtime_counts[evidence["status"]] += 1
        for field, sha_field, bytes_field in (
                ("log_file", "log_sha256", "log_bytes"),
                ("command_file", "command_sha256", "command_bytes")):
            name = evidence.get(field)
            if name is None:
                if evidence["status"] == "complete":
                    raise LabctlError("complete runtime-log evidence is missing a member")
                continue
            expected_sha = evidence.get(sha_field)
            expected_size = evidence.get(bytes_field)
            if (name not in diagnostic_names
                    or not isinstance(expected_sha, str) or not _SHA256_RE.fullmatch(expected_sha)
                    or type(expected_size) is not int or expected_size < 0):
                raise LabctlError("result bundle runtime-log member binding is invalid")
            payload = archive.read(logical_names[name])
            if (len(payload) != expected_size
                    or hashlib.sha256(payload).hexdigest() != expected_sha):
                raise LabctlError("result bundle runtime-log member binding mismatches")
            referenced_diagnostics.add(name)
    if referenced_diagnostics != set(diagnostic_names):
        raise LabctlError("result bundle runtime diagnostics are not bound by result rows")
    declared_counts = manifest.get("runtime_log_counts")
    if declared_counts is not None and declared_counts != runtime_counts:
        raise LabctlError("result bundle runtime-log counts are inconsistent")

    # These keys are part of the v3/v4 contract even when all three arrays are empty. Omitting them
    # must not silently downgrade a current archive to v2's permissive readiness semantics.
    current_names = manifest.get("current_readiness_snapshots")
    evidence_names = manifest.get("physical_source_evidence")
    bindings = manifest.get("readiness_evidence_bindings")
    for label, values in (
        ("current readiness snapshots", current_names),
        ("physical source evidence", evidence_names),
        ("readiness evidence bindings", bindings),
    ):
        if not isinstance(values, list):
            raise LabctlError(f"result bundle {label} must be an array")
    if (any(not isinstance(name, str) or name not in logical_names
            for name in current_names + evidence_names)
            or len(current_names) != len(set(current_names))
            or len(evidence_names) != len(set(evidence_names))):
        raise LabctlError("result bundle readiness member declarations are invalid")

    def readiness_member(name: str, leaf: str) -> bool:
        parts = pathlib.PurePosixPath(name).parts
        return len(parts) == 3 and parts[0] == "readiness" and parts[2] == leaf

    def evidence_member(name: str) -> bool:
        parts = pathlib.PurePosixPath(name).parts
        if len(parts) != 3 or parts[0] != "readiness":
            return False
        if multi_source:
            return parts[2] in {
                "physical-source-evidence-hsb.json",
                "physical-source-evidence-v4l2.json",
            }
        return parts[2] == "physical-source-evidence.json"

    if (any(not readiness_member(name, "current.json") for name in current_names)
            or any(not evidence_member(name) for name in evidence_names)):
        raise LabctlError("result bundle readiness member paths are invalid")
    embedded_current = {
        name for name in logical_names if readiness_member(name, "current.json")
    }
    embedded_evidence = {
        name for name in logical_names
        if evidence_member(name)
    }
    if embedded_current != set(current_names) or embedded_evidence != set(evidence_names):
        raise LabctlError("result bundle contains undeclared readiness evidence members")
    if any(not isinstance(binding, dict) for binding in bindings):
        raise LabctlError("result bundle readiness evidence binding is invalid")
    bound_evidence = [binding.get("physical_evidence") for binding in bindings]
    if (any(not isinstance(name, str) for name in bound_evidence)
            or sorted(bound_evidence) != sorted(evidence_names)
            or len(bound_evidence) != len(set(bound_evidence))):
        raise LabctlError("result bundle physical evidence is not bound exactly once")

    decoded_members: dict[str, tuple[dict[str, Any], bytes]] = {}

    def read_object(name: str, label: str) -> tuple[dict[str, Any], bytes]:
        if name in decoded_members:
            return decoded_members[name]
        if name not in logical_names:
            raise LabctlError(f"result bundle {label} member is missing")
        payload = archive.read(logical_names[name])
        if len(payload) > _MAX_READINESS_MEMBER_BYTES:
            raise LabctlError(f"result bundle {label} exceeds the 4 MiB limit")
        try:
            value = json.loads(payload)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LabctlError(f"result bundle {label} is invalid JSON") from exc
        if not isinstance(value, dict):
            raise LabctlError(f"result bundle {label} must be a JSON object")
        decoded_members[name] = (value, payload)
        return decoded_members[name]

    embedded_catalog_sha256 = None
    if bindings:
        catalog, _catalog_payload = read_object(
            "catalog/catalog.json", "descriptor catalog"
        )
        try:
            embedded_catalog_sha256 = canonical_sha256(catalog)
        except (TypeError, ValueError) as exc:
            raise LabctlError(
                "result bundle descriptor catalog is not canonically encodable"
            ) from exc

    seen_current = set()
    bound_sources_by_current: dict[str, set[str]] = {}
    for binding in bindings:
        required = {
            "device_uuid", "source", "current_readiness", "physical_evidence",
            "evidence_sha256",
        }
        if set(binding) != required:
            raise LabctlError("result bundle readiness evidence binding fields are invalid")
        device_uuid = binding["device_uuid"]
        source = binding["source"]
        current_name = binding["current_readiness"]
        evidence_name = binding["physical_evidence"]
        expected_sha = binding["evidence_sha256"]
        if (not isinstance(device_uuid, str) or not device_uuid
                or source not in {"hsb", "v4l2"}
                or current_name not in current_names
                or not isinstance(expected_sha, str) or not _SHA256_RE.fullmatch(expected_sha)):
            raise LabctlError("result bundle readiness evidence binding identity is invalid")
        if (not multi_source and current_name in seen_current) \
                or (multi_source and source in bound_sources_by_current.get(current_name, set())):
            raise LabctlError("result bundle current readiness is bound more than once")
        seen_current.add(current_name)
        bound_sources_by_current.setdefault(current_name, set()).add(source)
        current, _current_payload = read_object(current_name, "current readiness")
        evidence, evidence_payload = read_object(evidence_name, "physical evidence")
        actual_sha = hashlib.sha256(evidence_payload).hexdigest()
        if actual_sha != expected_sha:
            raise LabctlError("result bundle physical evidence binding checksum mismatches")
        readiness = current.get("readiness")
        if (current.get("device_uuid") != device_uuid or not isinstance(readiness, dict)
                or (not multi_source and (
                    readiness.get("selected_source") != source
                    or readiness.get("qualification_scope") != "physical_and_synthetic"))):
            raise LabctlError("result bundle current readiness identity is inconsistent")
        if multi_source and not evidence_name.endswith(
                f"physical-source-evidence-{source}.json"):
            raise LabctlError("result bundle physical evidence path/source is inconsistent")
        sources = readiness.get("source_evidence")
        source_state = sources.get(source) if isinstance(sources, dict) else None
        validation = (source_state or {}).get("validation") if isinstance(
            source_state, dict) else None
        if (not isinstance(validation, dict) or validation.get("status") != "ready"
                or validation.get("evidence_sha256") != actual_sha):
            raise LabctlError("result bundle readiness does not reference its physical evidence")
        current_target = current.get("target_fingerprint_sha256")
        evidence_target = evidence.get("target_fingerprint_sha256")
        evidence_digests = (
            evidence.get("environment_sha256"),
            evidence.get("configuration_sha256"),
            evidence.get("catalog_sha256"),
        )
        validation_digests = (
            validation.get("environment_sha256"),
            validation.get("configuration_sha256"),
        )
        if (not isinstance(current_target, str) or not _SHA256_RE.fullmatch(current_target)
                or not isinstance(evidence_target, str)
                or not _SHA256_RE.fullmatch(evidence_target)):
            raise LabctlError(
                "result bundle physical evidence target fingerprint is malformed"
            )
        if (any(not isinstance(value, str) or not _SHA256_RE.fullmatch(value)
                for value in evidence_digests + validation_digests)):
            raise LabctlError("result bundle physical evidence digest is malformed")
        if (evidence.get("schema") != PHYSICAL_SOURCE_EVIDENCE_SCHEMA
                or evidence.get("policy") != PHYSICAL_SOURCE_POLICY
                or evidence.get("policy_version") != PHYSICAL_SOURCE_POLICY_VERSION
                or validation.get("schema") != PHYSICAL_SOURCE_EVIDENCE_SCHEMA
                or validation.get("policy") != PHYSICAL_SOURCE_POLICY
                or validation.get("policy_version") != PHYSICAL_SOURCE_POLICY_VERSION):
            raise LabctlError("result bundle physical evidence policy is unsupported")
        if (evidence.get("qualification_policy_version") != manifest_policy
                or type(evidence.get("qualification_policy_version")) is not int):
            raise LabctlError(
                "result bundle physical evidence qualification policy is inconsistent"
            )
        if evidence.get("catalog_sha256") != embedded_catalog_sha256:
            raise LabctlError(
                "result bundle physical evidence catalog does not match its snapshot"
            )
        if (evidence.get("device_uuid") != device_uuid or evidence.get("source") != source
                or evidence_target != current_target
                or evidence.get("environment_sha256") != validation.get("environment_sha256")
                or evidence.get("configuration_sha256")
                    != validation.get("configuration_sha256")
                or evidence.get("created_at") != validation.get("validated_at")
                or evidence.get("coverage") != validation.get("coverage")
                or evidence.get("metric_scope") != validation.get("metric_scope")):
            raise LabctlError("result bundle physical evidence semantics are inconsistent")

    # A current snapshot is allowed to be unbound only when it makes no active physical-readiness
    # claim (for example a synthetic-only host). Otherwise a v3 archive could omit all evidence
    # arrays yet still present ``physical_and_synthetic`` readiness as if it were verified.
    for current_name in current_names:
        current, _payload = read_object(current_name, "current readiness")
        readiness = current.get("readiness")
        device_uuid = current.get("device_uuid")
        if not isinstance(device_uuid, str) or not device_uuid or not isinstance(readiness, dict):
            raise LabctlError("result bundle current readiness snapshot is malformed")
        selected = readiness.get("selected_source")
        sources = readiness.get("source_evidence")
        source_state = sources.get(selected) if isinstance(sources, dict) else None
        validation = (source_state or {}).get("validation") if isinstance(
            source_state, dict) else None
        validation_ready = (
            selected in {"hsb", "v4l2"}
            and isinstance(validation, dict)
            and validation.get("status") == "ready"
        )
        scope_ready = readiness.get("qualification_scope") == "physical_and_synthetic"
        if validation_ready != scope_ready:
            raise LabctlError("result bundle current physical readiness claim is inconsistent")
        if multi_source:
            if (not isinstance(sources, dict)
                    or sources.get("selected") != selected):
                raise LabctlError(
                    "result bundle v4 selected source is inconsistent with source evidence")
            if readiness.get("qualification_scope") != derive_qualification_scope(readiness):
                raise LabctlError(
                    "result bundle v4 qualification_scope is inconsistent with current readiness")
            ready_sources = {
                source for source in ("hsb", "v4l2")
                if isinstance(sources.get(source), dict)
                and isinstance(sources[source].get("validation"), dict)
                and sources[source]["validation"].get("status") == "ready"
            } if isinstance(sources, dict) else set()
            if bound_sources_by_current.get(current_name, set()) != ready_sources:
                raise LabctlError(
                    "result bundle current physical readiness is not evidence-bound exactly once")
            if readiness.get("validated_sources") != current_validated_sources(readiness):
                raise LabctlError(
                    "result bundle v4 validated_sources is inconsistent with current readiness")
        elif scope_ready and current_name not in seen_current:
            raise LabctlError("result bundle current physical readiness is not evidence-bound")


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
    """Talk to both the legacy local API and token-protected dashboard server."""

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
        timeout: float | None = None,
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
            with urllib.request.urlopen(
                request, timeout=self.timeout if timeout is None else timeout
            ) as response:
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
        self, host_id: int, config: dict[str, Any], label: str, repeats: int, samples: int,
        graphics_expected: bool | None = None,
    ) -> dict[str, Any]:
        repeats, samples = validate_benchmark_registration(repeats, samples)
        try:
            label = validate_benchmark_label(label)
        except ValueError as exc:
            raise LabctlError(str(exc)) from exc
        if graphics_expected is not None and type(graphics_expected) is not bool:
            raise LabctlError("graphics_expected must be a boolean")
        payload = {
            "action": "register",
            "host_id": host_id,
            "config": config,
            "label": label,
            "repeats": repeats,
            "samples": samples,
        }
        if graphics_expected is not None:
            payload["graphics_expected"] = graphics_expected
        return self.post_json("/benchmark", payload)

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

    def benchmark_validate_source(
        self, host_id: int, experiment_ids: list[int], *, apply: bool,
        source: str | None = None,
    ) -> dict[str, Any]:
        if (type(host_id) is not int or not 1 <= host_id <= 255
                or not isinstance(experiment_ids, list) or len(experiment_ids) != 2
                or any(type(value) is not int or value <= 0 for value in experiment_ids)
                or len(set(experiment_ids)) != 2 or type(apply) is not bool):
            raise LabctlError(
                "physical source validation requires one host, two distinct experiment IDs, "
                "and a boolean apply decision")
        if source is not None and source not in {"hsb", "v4l2"}:
            raise LabctlError("physical source must be hsb or v4l2")
        payload = {
            "action": "validate_source",
            "host_id": host_id,
            "exp_ids": list(experiment_ids),
            "apply": apply,
        }
        if source is not None:
            payload["source"] = source
        return self.post_json("/benchmark", payload)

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
        if not isinstance(phase, str) or phase not in _BENCHMARK_RUN_PHASES | {"idle"}:
            raise LabctlError("dashboard benchmark status phase is invalid")

        run = value.get("run")
        if run is not None:
            if phase == "idle":
                raise LabctlError("dashboard benchmark idle status must not include run details")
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
            if not value["active"] and phase not in _BENCHMARK_TERMINAL_PHASES:
                raise LabctlError(
                    "dashboard benchmark inactive run phase is not terminal"
                )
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
        graphics = value.get("graphics")
        if requested_host_id is None:
            if graphics is not None:
                raise LabctlError("whole-lab benchmark status must not claim one GDM state")
        else:
            if not isinstance(graphics, dict) or type(graphics.get("fresh")) is not bool:
                raise LabctlError("dashboard benchmark GDM status is invalid")
            enabled = graphics.get("enabled")
            observed_at = graphics.get("observed_at")
            source = graphics.get("source")
            if enabled is not None and type(enabled) is not bool:
                raise LabctlError("dashboard benchmark GDM enabled state is invalid")
            if (observed_at is not None
                    and (isinstance(observed_at, bool)
                         or not isinstance(observed_at, (int, float))
                         or not math.isfinite(observed_at) or observed_at < 0)):
                raise LabctlError("dashboard benchmark GDM observation time is invalid")
            if source is not None and (not isinstance(source, str) or len(source) > 64):
                raise LabctlError("dashboard benchmark GDM observation source is invalid")
            if graphics["fresh"] and (
                    type(enabled) is not bool or observed_at is None or not source):
                raise LabctlError("dashboard benchmark fresh GDM status lacks evidence")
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
                phase = status["phase"]
                if phase in {"failed", "stopped"}:
                    message = ((status.get("run") or {}).get("message") or "no detail")
                    raise LabctlError(
                        f"benchmark ended in {phase} phase: {message}"
                    )
                if phase == "done" or (phase == "idle" and status.get("run") is None):
                    return status
                # `_validate_status_payload` already enforces this invariant. Keep the explicit
                # fail-closed guard here so a mocked, subclassed, or future status adapter cannot
                # turn a non-terminal inactive run into a successful agent decision.
                raise LabctlError(
                    f"benchmark ended in unsupported inactive phase: {phase}"
                )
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
        if len(body) > _MAX_RESULT_BUNDLE_BYTES:
            raise LabctlError("result bundle exceeds the 300 MiB compressed input limit")
        try:
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                infos = archive.infolist()
                if any(
                    info.file_size < 0 or info.compress_size < 0
                    or info.file_size > _MAX_RESULT_BUNDLE_MEMBER_BYTES
                    for info in infos
                ):
                    raise LabctlError(
                        "result bundle contains an invalid or oversized ZIP member"
                    )
                if sum(info.file_size for info in infos) > (
                        _MAX_RESULT_BUNDLE_UNCOMPRESSED_BYTES):
                    raise LabctlError(
                        "result bundle exceeds the 256 MiB uncompressed input limit"
                    )
                # v1 bundles were flat at the ZIP root. v2 and v3 wrap every file in exactly one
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
                if schema not in {
                        _RESULT_BUNDLE_V1, _RESULT_BUNDLE_V2,
                        _RESULT_BUNDLE_V3, _RESULT_BUNDLE_V4}:
                    raise LabctlError("result bundle manifest schema is unsupported")
                if schema == _RESULT_BUNDLE_V1 and archive_root:
                    raise LabctlError("result bundle v1 must use the flat archive layout")
                if schema in {
                        _RESULT_BUNDLE_V2, _RESULT_BUNDLE_V3, _RESULT_BUNDLE_V4
                } and not archive_root:
                    raise LabctlError(
                        "result bundle v2/v3 must use exactly one top-level directory; "
                        "the same wrapped-layout rule applies to v4"
                    )
                if (schema in {_RESULT_BUNDLE_V2, _RESULT_BUNDLE_V3, _RESULT_BUNDLE_V4}
                        and manifest.get("archive_root") != archive_root):
                    raise LabctlError(
                        "result bundle archive_root does not match its top-level directory"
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
                if schema in {_RESULT_BUNDLE_V3, _RESULT_BUNDLE_V4}:
                    _verify_readiness_bindings(
                        archive, logical_names, manifest,
                        multi_source=schema == _RESULT_BUNDLE_V4,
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
            body, ctype = self.request(
                "POST", "/benchmark/export", payload,
                max_bytes=_MAX_RESULT_BUNDLE_BYTES,
                timeout=_RESULT_BUNDLE_TIMEOUT_SECONDS,
            )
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
                body, ctype = self.request(
                    "GET", path, max_bytes=_MAX_RESULT_BUNDLE_BYTES,
                    timeout=_RESULT_BUNDLE_TIMEOUT_SECONDS,
                )
            except LabctlError:
                continue
            if body.startswith(b"PK\x03\x04") or ctype in {"application/zip", "application/x-zip-compressed"}:
                return self._write_verified_bundle(destination, body)

        json_path = "/benchmark/export?fmt=json"
        if host_id is not None:
            json_path += f"&host_id={host_id}"
        body, _ = self.request(
            "GET", json_path, max_bytes=_MAX_LEGACY_RESULT_JSON_BYTES,
            timeout=_RESULT_BUNDLE_TIMEOUT_SECONDS,
        )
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
