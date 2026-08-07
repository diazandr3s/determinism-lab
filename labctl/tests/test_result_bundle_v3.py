from __future__ import annotations

import copy
import hashlib
import io
import json
import unittest
import zipfile
from unittest import mock

import labctl.api as api
from labctl.api import DashboardClient, _result_bundle_layout
from labctl.errors import LabctlError
from labctl.source_validation import (
    PHYSICAL_SOURCE_EVIDENCE_SCHEMA,
    PHYSICAL_SOURCE_POLICY,
    PHYSICAL_SOURCE_POLICY_VERSION,
    RESULT_QUALIFICATION_POLICY_VERSION,
    canonical_sha256,
)


class ResultBundleV3VerifierTests(unittest.TestCase):
    ROOT = "determinism-lab-result-bundle-20260806T120000Z-fixture"
    CURRENT = "readiness/device/current.json"
    EVIDENCE = "readiness/device/physical-source-evidence.json"
    DEVICE_UUID = "11111111-2222-4333-8444-555555555555"
    TARGET_FINGERPRINT = "9" * 64
    CATALOG = {
        "schema": "determinism-lab/catalog-fixture/v1",
        "applications": [],
    }

    @staticmethod
    def _json(value):
        return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()

    @staticmethod
    def _zip(files):
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            for name, data in files.items():
                archive.writestr(name, data)
        return output.getvalue()

    @classmethod
    def _base_documents(cls):
        coverage = {
            "samples_per_repeat": 2_000,
            "topologies": ["single_process", "distributed"],
        }
        metric_scope = {
            "critical_host_path": "comparison-grade",
            "photon_to_memory": "experimental",
            "sensor_readout": "comparison-grade",
        }
        evidence = {
            "schema": PHYSICAL_SOURCE_EVIDENCE_SCHEMA,
            "policy": PHYSICAL_SOURCE_POLICY,
            "policy_version": PHYSICAL_SOURCE_POLICY_VERSION,
            "qualification_policy_version": RESULT_QUALIFICATION_POLICY_VERSION,
            "device_uuid": cls.DEVICE_UUID,
            "source": "hsb",
            "target_fingerprint_sha256": cls.TARGET_FINGERPRINT,
            "environment_sha256": "e" * 64,
            "configuration_sha256": "c" * 64,
            "catalog_sha256": canonical_sha256(cls.CATALOG),
            "created_at": "2026-08-06T12:00:00Z",
            "coverage": coverage,
            "metric_scope": metric_scope,
        }
        evidence_sha256 = hashlib.sha256(cls._json(evidence)).hexdigest()
        current = {
            "device_uuid": cls.DEVICE_UUID,
            "target_fingerprint_sha256": cls.TARGET_FINGERPRINT,
            "readiness": {
                "selected_source": "hsb",
                "qualification_scope": "physical_and_synthetic",
                "source_evidence": {
                    "hsb": {
                        "validation": {
                            "schema": PHYSICAL_SOURCE_EVIDENCE_SCHEMA,
                            "status": "ready",
                            "policy": PHYSICAL_SOURCE_POLICY,
                            "policy_version": PHYSICAL_SOURCE_POLICY_VERSION,
                            "evidence_sha256": evidence_sha256,
                            "environment_sha256": evidence["environment_sha256"],
                            "configuration_sha256": evidence["configuration_sha256"],
                            "validated_at": evidence["created_at"],
                            "coverage": copy.deepcopy(coverage),
                            "metric_scope": copy.deepcopy(metric_scope),
                        },
                    },
                },
            },
        }
        manifest = {
            "schema": "determinism-lab/result-bundle/v3",
            "archive_root": cls.ROOT,
            "qualification_policy_version": RESULT_QUALIFICATION_POLICY_VERSION,
            "current_readiness_snapshots": [cls.CURRENT],
            "physical_source_evidence": [cls.EVIDENCE],
            "readiness_evidence_bindings": [{
                "device_uuid": cls.DEVICE_UUID,
                "source": "hsb",
                "current_readiness": cls.CURRENT,
                "physical_evidence": cls.EVIDENCE,
                "evidence_sha256": evidence_sha256,
            }],
        }
        return manifest, current, {cls.EVIDENCE: evidence}

    @classmethod
    def _bundle(cls, manifest, current, evidence_by_name, *, root=None, catalog=None,
                summary=None):
        logical_files = {
            "manifest.json": cls._json(manifest),
            "summary.json": cls._json([] if summary is None else summary),
            "catalog/catalog.json": cls._json(
                cls.CATALOG if catalog is None else catalog
            ),
            cls.CURRENT: cls._json(current),
            **{
                name: cls._json(evidence)
                for name, evidence in evidence_by_name.items()
            },
        }
        logical_files["SHA256SUMS"] = "".join(
            f"{hashlib.sha256(payload).hexdigest()}  {name}\n"
            for name, payload in sorted(logical_files.items())
        ).encode()
        prefix = f"{cls.ROOT if root is None else root}/" if root is None or root else ""
        return cls._zip({prefix + name: payload for name, payload in logical_files.items()})

    @classmethod
    def _resign_physical_evidence(cls, manifest, current, evidence):
        digest = hashlib.sha256(cls._json(evidence)).hexdigest()
        manifest["readiness_evidence_bindings"][0]["evidence_sha256"] = digest
        current["readiness"]["source_evidence"]["hsb"]["validation"][
            "evidence_sha256"
        ] = digest

    def test_valid_v3_fixture_is_accepted(self):
        manifest, current, evidence = self._base_documents()
        DashboardClient._verify_bundle(self._bundle(manifest, current, evidence))

    def test_verifier_bounds_compressed_member_and_total_uncompressed_bytes(self):
        manifest, current, evidence = self._base_documents()
        bundle = self._bundle(manifest, current, evidence)
        with mock.patch.object(api, "_MAX_RESULT_BUNDLE_BYTES", len(bundle) - 1), \
                self.assertRaisesRegex(LabctlError, "compressed input limit"):
            DashboardClient._verify_bundle(bundle)
        with mock.patch.object(api, "_MAX_RESULT_BUNDLE_MEMBER_BYTES", 1), \
                self.assertRaisesRegex(LabctlError, "oversized ZIP member"):
            DashboardClient._verify_bundle(bundle)
        with mock.patch.object(api, "_MAX_RESULT_BUNDLE_UNCOMPRESSED_BYTES", 1), \
                self.assertRaisesRegex(LabctlError, "uncompressed input limit"):
            DashboardClient._verify_bundle(bundle)

    def test_v3_rejects_archive_checksum_and_binding_digest_mismatches(self):
        manifest, current, evidence_by_name = self._base_documents()
        valid = self._bundle(manifest, current, evidence_by_name)
        with zipfile.ZipFile(io.BytesIO(valid)) as archive:
            physical_files = {
                info.filename: archive.read(info.filename)
                for info in archive.infolist()
            }
        evidence_path = f"{self.ROOT}/{self.EVIDENCE}"
        physical_files[evidence_path] += b" "
        with self.assertRaisesRegex(LabctlError, "checksum mismatch"):
            DashboardClient._verify_bundle(self._zip(physical_files))

        manifest, current, evidence_by_name = self._base_documents()
        manifest["readiness_evidence_bindings"][0]["evidence_sha256"] = "0" * 64
        with self.assertRaisesRegex(LabctlError, "binding checksum mismatches"):
            DashboardClient._verify_bundle(
                self._bundle(manifest, current, evidence_by_name)
            )

    def test_v3_rejects_current_and_evidence_identity_or_target_mismatches(self):
        cases = (
            ("current device", lambda _m, current, _e: current.__setitem__(
                "device_uuid", "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
            ), "current readiness identity"),
            ("current source", lambda _m, current, _e: current["readiness"].__setitem__(
                "selected_source", "v4l2"
            ), "current readiness identity"),
            ("evidence device", lambda _m, _c, evidence: evidence.__setitem__(
                "device_uuid", "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
            ), "physical evidence semantics"),
            ("evidence source", lambda _m, _c, evidence: evidence.__setitem__(
                "source", "v4l2"
            ), "physical evidence semantics"),
            ("current target", lambda _m, current, _e: current.__setitem__(
                "target_fingerprint_sha256", "8" * 64
            ), "physical evidence semantics"),
            ("evidence target", lambda _m, _c, evidence: evidence.__setitem__(
                "target_fingerprint_sha256", "8" * 64
            ), "physical evidence semantics"),
        )
        evidence_mutations = {"evidence device", "evidence source", "evidence target"}
        for label, mutate, message in cases:
            with self.subTest(label=label):
                manifest, current, evidence_by_name = self._base_documents()
                evidence = evidence_by_name[self.EVIDENCE]
                mutate(manifest, current, evidence)
                if label in evidence_mutations:
                    self._resign_physical_evidence(manifest, current, evidence)
                with self.assertRaisesRegex(LabctlError, message):
                    DashboardClient._verify_bundle(
                        self._bundle(manifest, current, evidence_by_name)
                    )

    def test_v3_rejects_null_or_malformed_physical_target_fingerprints(self):
        cases = (
            (None, None),
            ("9" * 63, "9" * 63),
            ("A" * 64, "A" * 64),
            (self.TARGET_FINGERPRINT, None),
            (None, self.TARGET_FINGERPRINT),
        )
        for current_target, evidence_target in cases:
            with self.subTest(current=current_target, evidence=evidence_target):
                manifest, current, evidence_by_name = self._base_documents()
                evidence = evidence_by_name[self.EVIDENCE]
                current["target_fingerprint_sha256"] = current_target
                evidence["target_fingerprint_sha256"] = evidence_target
                self._resign_physical_evidence(manifest, current, evidence)
                with self.assertRaisesRegex(LabctlError, "target fingerprint is malformed"):
                    DashboardClient._verify_bundle(
                        self._bundle(manifest, current, evidence_by_name)
                    )

    def test_v3_rejects_stale_manifest_row_and_evidence_qualification_policies(self):
        manifest, current, evidence_by_name = self._base_documents()
        manifest["qualification_policy_version"] -= 1
        with self.assertRaisesRegex(LabctlError, "qualification policy version is unsupported"):
            DashboardClient._verify_bundle(
                self._bundle(manifest, current, evidence_by_name)
            )

        manifest, current, evidence_by_name = self._base_documents()
        with self.assertRaisesRegex(LabctlError, "row qualification policy does not match"):
            DashboardClient._verify_bundle(self._bundle(
                manifest, current, evidence_by_name,
                summary=[{"qualification_policy_version": manifest[
                    "qualification_policy_version"] - 1}],
            ))

        manifest, current, evidence_by_name = self._base_documents()
        evidence = evidence_by_name[self.EVIDENCE]
        evidence["qualification_policy_version"] -= 1
        self._resign_physical_evidence(manifest, current, evidence)
        with self.assertRaisesRegex(
                LabctlError, "physical evidence qualification policy is inconsistent"):
            DashboardClient._verify_bundle(
                self._bundle(manifest, current, evidence_by_name)
            )

    def test_v3_rejects_unsupported_physical_evidence_and_reference_policies(self):
        evidence_cases = (
            ("schema", "determinism-lab/physical-source-evidence/v0"),
            ("policy", "physical-baseline-obsolete"),
            ("policy_version", PHYSICAL_SOURCE_POLICY_VERSION - 1),
        )
        for field, value in evidence_cases:
            with self.subTest(location="evidence", field=field):
                manifest, current, evidence_by_name = self._base_documents()
                evidence = evidence_by_name[self.EVIDENCE]
                evidence[field] = value
                self._resign_physical_evidence(manifest, current, evidence)
                with self.assertRaisesRegex(LabctlError, "physical evidence policy is unsupported"):
                    DashboardClient._verify_bundle(
                        self._bundle(manifest, current, evidence_by_name)
                    )

        for field, value in evidence_cases:
            with self.subTest(location="reference", field=field):
                manifest, current, evidence_by_name = self._base_documents()
                current["readiness"]["source_evidence"]["hsb"]["validation"][field] = value
                with self.assertRaisesRegex(LabctlError, "physical evidence policy is unsupported"):
                    DashboardClient._verify_bundle(
                        self._bundle(manifest, current, evidence_by_name)
                    )

    def test_v3_rejects_malformed_physical_identity_digests(self):
        cases = (
            ("environment_sha256", None),
            ("environment_sha256", "E" * 64),
            ("configuration_sha256", "c" * 63),
            ("catalog_sha256", None),
        )
        for field, value in cases:
            with self.subTest(field=field, value=value):
                manifest, current, evidence_by_name = self._base_documents()
                evidence = evidence_by_name[self.EVIDENCE]
                evidence[field] = value
                if field in {"environment_sha256", "configuration_sha256"}:
                    current["readiness"]["source_evidence"]["hsb"]["validation"][
                        field
                    ] = value
                self._resign_physical_evidence(manifest, current, evidence)
                with self.assertRaisesRegex(LabctlError, "physical evidence digest is malformed"):
                    DashboardClient._verify_bundle(
                        self._bundle(manifest, current, evidence_by_name)
                    )

    def test_v3_binds_physical_evidence_catalog_to_embedded_snapshot(self):
        manifest, current, evidence_by_name = self._base_documents()
        evidence = evidence_by_name[self.EVIDENCE]
        evidence["catalog_sha256"] = "0" * 64
        self._resign_physical_evidence(manifest, current, evidence)
        with self.assertRaisesRegex(LabctlError, "catalog does not match its snapshot"):
            DashboardClient._verify_bundle(
                self._bundle(manifest, current, evidence_by_name)
            )

        manifest, current, evidence_by_name = self._base_documents()
        changed_catalog = copy.deepcopy(self.CATALOG)
        changed_catalog["tampered"] = True
        with self.assertRaisesRegex(LabctlError, "catalog does not match its snapshot"):
            DashboardClient._verify_bundle(self._bundle(
                manifest, current, evidence_by_name, catalog=changed_catalog,
            ))

    def test_v3_rejects_validation_reference_digest_and_semantic_mismatches(self):
        cases = (
            ("digest", "evidence_sha256", "0" * 64,
             "does not reference its physical evidence"),
            ("environment", "environment_sha256", "d" * 64,
             "physical evidence semantics"),
        )
        for label, field, value, message in cases:
            with self.subTest(label=label):
                manifest, current, evidence_by_name = self._base_documents()
                current["readiness"]["source_evidence"]["hsb"]["validation"][field] = value
                with self.assertRaisesRegex(LabctlError, message):
                    DashboardClient._verify_bundle(
                        self._bundle(manifest, current, evidence_by_name)
                    )

    def test_v3_rejects_duplicate_and_unbound_physical_evidence(self):
        manifest, current, evidence_by_name = self._base_documents()
        manifest["physical_source_evidence"].append(self.EVIDENCE)
        with self.assertRaisesRegex(LabctlError, "member declarations are invalid"):
            DashboardClient._verify_bundle(self._bundle(manifest, current, evidence_by_name))

        manifest, current, evidence_by_name = self._base_documents()
        extra_name = "readiness/unbound-device/physical-source-evidence.json"
        evidence_by_name[extra_name] = copy.deepcopy(evidence_by_name[self.EVIDENCE])
        manifest["physical_source_evidence"].append(extra_name)
        with self.assertRaisesRegex(LabctlError, "not bound exactly once"):
            DashboardClient._verify_bundle(self._bundle(manifest, current, evidence_by_name))

    def test_v3_requires_contract_arrays_and_rejects_undeclared_members(self):
        for key in (
            "current_readiness_snapshots", "physical_source_evidence",
            "readiness_evidence_bindings",
        ):
            with self.subTest(missing=key):
                manifest, current, evidence_by_name = self._base_documents()
                manifest.pop(key)
                with self.assertRaisesRegex(LabctlError, "must be an array"):
                    DashboardClient._verify_bundle(
                        self._bundle(manifest, current, evidence_by_name)
                    )

        manifest, current, evidence_by_name = self._base_documents()
        manifest["physical_source_evidence"] = []
        manifest["readiness_evidence_bindings"] = []
        with self.assertRaisesRegex(LabctlError, "undeclared readiness evidence"):
            DashboardClient._verify_bundle(
                self._bundle(manifest, current, evidence_by_name)
            )

    def test_v3_requires_every_active_physical_current_snapshot_to_be_bound(self):
        manifest, current, _evidence_by_name = self._base_documents()
        manifest["physical_source_evidence"] = []
        manifest["readiness_evidence_bindings"] = []
        with self.assertRaisesRegex(LabctlError, "physical readiness is not evidence-bound"):
            DashboardClient._verify_bundle(self._bundle(manifest, current, {}))

        # A synthetic-only current snapshot has no physical artifact to bind and remains valid.
        current["readiness"] = {
            "selected_source": "synthetic",
            "qualification_scope": "synthetic",
            "source_evidence": {"synthetic": {"smoke_status": "ready"}},
        }
        DashboardClient._verify_bundle(self._bundle(manifest, current, {}))

        manifest, current, evidence_by_name = self._base_documents()
        manifest["readiness_evidence_bindings"].append(
            copy.deepcopy(manifest["readiness_evidence_bindings"][0])
        )
        with self.assertRaisesRegex(LabctlError, "not bound exactly once"):
            DashboardClient._verify_bundle(self._bundle(manifest, current, evidence_by_name))

    def test_flat_v3_layout_is_rejected(self):
        manifest, current, evidence_by_name = self._base_documents()
        with self.assertRaisesRegex(LabctlError, "v2/v3 must use exactly one"):
            DashboardClient._verify_bundle(
                self._bundle(manifest, current, evidence_by_name, root="")
            )

    def test_legacy_wrapped_v2_physical_bundle_remains_accepted(self):
        manifest, current, evidence_by_name = self._base_documents()
        manifest["schema"] = "determinism-lab/result-bundle/v2"
        manifest.pop("readiness_evidence_bindings")
        bundle = self._bundle(manifest, current, evidence_by_name)

        DashboardClient._verify_bundle(bundle)
        with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
            root, logical_names = _result_bundle_layout(archive.infolist())
            stored_manifest = json.loads(archive.read(logical_names["manifest.json"]))
        self.assertEqual(root, self.ROOT)
        self.assertEqual(
            stored_manifest["physical_source_evidence"], [self.EVIDENCE]
        )
        self.assertNotIn("readiness_evidence_bindings", stored_manifest)

    def test_v4_binds_two_independent_sources_to_one_current_snapshot(self):
        manifest, current, evidence_by_name = self._base_documents()
        manifest["schema"] = "determinism-lab/result-bundle/v4"
        hsb_name = "readiness/device/physical-source-evidence-hsb.json"
        hsb = evidence_by_name.pop(self.EVIDENCE)
        evidence_by_name[hsb_name] = hsb
        manifest["physical_source_evidence"] = [hsb_name]
        manifest["readiness_evidence_bindings"][0]["physical_evidence"] = hsb_name

        v4l2_name = "readiness/device/physical-source-evidence-v4l2.json"
        v4l2 = copy.deepcopy(hsb)
        v4l2.update({
            "source": "v4l2",
            "environment_sha256": "f" * 64,
            "configuration_sha256": "d" * 64,
        })
        v4l2_sha = hashlib.sha256(self._json(v4l2)).hexdigest()
        evidence_by_name[v4l2_name] = v4l2
        current["readiness"]["source_evidence"]["v4l2"] = {
            "validation": {
                "schema": PHYSICAL_SOURCE_EVIDENCE_SCHEMA,
                "status": "ready",
                "policy": PHYSICAL_SOURCE_POLICY,
                "policy_version": PHYSICAL_SOURCE_POLICY_VERSION,
                "evidence_sha256": v4l2_sha,
                "environment_sha256": v4l2["environment_sha256"],
                "configuration_sha256": v4l2["configuration_sha256"],
                "validated_at": v4l2["created_at"],
                "coverage": copy.deepcopy(v4l2["coverage"]),
                "metric_scope": copy.deepcopy(v4l2["metric_scope"]),
            },
        }
        current["readiness"].update({
            "smoke": {
                "single_process": "ready", "distributed": "ready", "load": True,
            },
            "validated_sources": ["synthetic", "hsb", "v4l2"],
        })
        current["readiness"]["source_evidence"]["synthetic"] = {
            "smoke_status": "ready",
        }
        current["readiness"]["source_evidence"]["selected"] = "hsb"
        manifest["physical_source_evidence"].append(v4l2_name)
        manifest["readiness_evidence_bindings"].append({
            "device_uuid": self.DEVICE_UUID,
            "source": "v4l2",
            "current_readiness": self.CURRENT,
            "physical_evidence": v4l2_name,
            "evidence_sha256": v4l2_sha,
        })

        DashboardClient._verify_bundle(self._bundle(manifest, current, evidence_by_name))

        # Re-signing every ZIP member is not enough to make a stale/forged summary authoritative.
        # v4 derives this stable list from current smoke and per-source validation state.
        current["readiness"]["validated_sources"] = ["synthetic", "hsb"]
        with self.assertRaisesRegex(LabctlError, "validated_sources is inconsistent"):
            DashboardClient._verify_bundle(
                self._bundle(manifest, current, evidence_by_name)
            )
        current["readiness"]["validated_sources"] = ["synthetic", "hsb", "v4l2"]

        current["readiness"]["source_evidence"]["selected"] = "v4l2"
        with self.assertRaisesRegex(LabctlError, "selected source is inconsistent"):
            DashboardClient._verify_bundle(
                self._bundle(manifest, current, evidence_by_name)
            )
        current["readiness"]["source_evidence"]["selected"] = "hsb"

        current["readiness"]["selected_source"] = "synthetic"
        current["readiness"]["source_evidence"]["selected"] = "synthetic"
        current["readiness"]["qualification_scope"] = "banana"
        with self.assertRaisesRegex(LabctlError, "qualification_scope is inconsistent"):
            DashboardClient._verify_bundle(
                self._bundle(manifest, current, evidence_by_name)
            )
        current["readiness"]["selected_source"] = "hsb"
        current["readiness"]["source_evidence"]["selected"] = "hsb"
        current["readiness"]["qualification_scope"] = "physical_and_synthetic"

        manifest["readiness_evidence_bindings"].pop()
        manifest["physical_source_evidence"].pop()
        evidence_by_name.pop(v4l2_name)
        with self.assertRaisesRegex(LabctlError, "not evidence-bound exactly once"):
            DashboardClient._verify_bundle(
                self._bundle(manifest, current, evidence_by_name)
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
