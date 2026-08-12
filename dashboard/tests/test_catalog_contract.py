#!/usr/bin/env python3
"""Catalog, offline-asset, and browser capability contract tests."""

from __future__ import annotations

import copy
import io
import json
from pathlib import Path
import re
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "dashboard" / "server"))
from labctl import catalog as descriptor_catalog  # noqa: E402
import platform_profile  # noqa: E402
import server  # noqa: E402
from labctl.request_schema import (  # noqa: E402
    application_contract,
    application_support_contract,
    validate_run_request,
)
from labctl.v4l2 import DEFAULT_V4L2_MODE  # noqa: E402

CATALOG_PATH = ROOT / "catalog" / "catalog.json"
DEPENDENCY_LOCK = ROOT / "catalog" / "dependency-lock.json"
INDEX = ROOT / "dashboard" / "web" / "index.html"
CORE = ROOT / "dashboard" / "web" / "js" / "core.js"
BENCHMARK_CONFIGS = ROOT / "configs" / "benchmark"


class CatalogContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))

    def test_required_sections_and_unique_ids(self):
        self.assertEqual(self.catalog["schema_version"], 1)
        for section in ("applications", "sources", "workloads", "metrics", "platforms"):
            values = self.catalog[section]
            ids = [item["id"] for item in values]
            self.assertTrue(values, section)
            self.assertEqual(len(ids), len(set(ids)), section)

    def test_shared_validator_accepts_the_canonical_catalog(self):
        candidate = copy.deepcopy(self.catalog)
        self.assertIs(descriptor_catalog.validate_catalog(candidate), candidate)

    def test_observe_only_host_span_application_extension_is_typed(self):
        candidate = copy.deepcopy(self.catalog)
        candidate["metrics"].append({
            "id": "fixture_host_span", "wire_id": 1001,
            "label": "Fixture Host Span", "kind": "span", "unit": "ns",
            "clock_domain": "host", "state_field": "fixture_host_span",
            "ui_key": "fx", "ui_color": "#8b5cf6", "ui_group": "pipeline",
            "ui_subtitle": "approved fixture start → approved fixture end",
            "chart_label": "fixture host span (ms)",
            "observation_semantics": "Same-process host-monotonic start to completion.",
            "default_qualification": {
                "status": "experimental",
                "interpretation": "owner-reviewed-host-span",
                "reason": "Comparison remains experimental until instrumentation overhead is qualified."
            },
            "aggregations": ["p50", "p90", "p99", "mean", "std", "min", "max", "abs_jitter"],
        })
        candidate["applications"].append({
            "id": "fixture-observer", "label": "Fixture Observer",
            "topology": "single-process", "runner_adapter": "host-span-artifact",
            "runtime_kind": "native",
            "binary": "fixture_observer", "roles": ["measurement"],
            "scheduling_roles": [],
            "source_ids": ["synthetic"], "workload_ids": ["off"],
            "metric_ids": ["fixture_host_span"],
            "required_capabilities": ["nvidia-gpu", "holoscan-sdk"],
            "smoke_scenarios": ["finite-host-span"],
        })
        self.assertIs(descriptor_catalog.validate_catalog(candidate), candidate)

        bad = copy.deepcopy(candidate)
        bad["applications"][-1]["roles"] = ["critical"]
        with self.assertRaisesRegex(ValueError, "invalid roles"):
            descriptor_catalog.validate_catalog(bad)

    def test_explicit_application_ids_scale_beyond_one_app_per_topology(self):
        applications = copy.deepcopy(self.catalog["applications"])
        third = copy.deepcopy(applications[1])
        third["id"] = "critical-path-distributed-alt"
        applications.append(third)
        topologies, legacy = application_contract(
            applications, self.catalog["default_application_id"])
        support = application_support_contract(applications)
        common = {
            "application_topologies": topologies,
            "legacy_application_ids": legacy,
            "application_support": support,
            "ai_models": ("DA3-SMALL", "DA3-BASE"),
        }
        self.assertEqual(validate_run_request(
            {"application_id": third["id"], "source": "sim"}, **common), "")
        self.assertIn("ambiguous", validate_run_request(
            {"distributed": True, "source": "sim"}, **common))

    def test_application_subsets_fail_closed_without_treating_inactive_ai_fields_as_load(self):
        applications = copy.deepcopy(self.catalog["applications"])
        restricted = copy.deepcopy(applications[0])
        restricted["id"] = "restricted"
        restricted["source_ids"] = ["synthetic"]
        restricted["workload_ids"] = ["roi"]
        restricted["metric_ids"] = ["critical_host_path"]
        applications.append(restricted)
        topologies, legacy = application_contract(
            applications, self.catalog["default_application_id"])
        common = {
            "application_topologies": topologies,
            "legacy_application_ids": legacy,
            "application_support": application_support_contract(applications),
            "ai_models": ("DA3-SMALL", "DA3-BASE"),
        }
        inactive = {"application_id": "restricted", "source": "sim", "kernel": "roi",
                    "load": False, "ai_model": "DA3-BASE", "ai_size": 714}
        self.assertEqual(validate_run_request(inactive, **common), "")
        self.assertIn("does not support source", validate_run_request(
            {**inactive, "source": "v4l2"}, **common))
        self.assertIn("depth-anything-v3", validate_run_request(
            {**inactive, "load": True}, **common))

    def test_reviewed_benchmark_templates_match_the_typed_request_contract(self):
        applications = self.catalog["applications"]
        topologies, legacy = application_contract(
            applications, self.catalog["default_application_id"])
        common = {
            "application_topologies": topologies,
            "legacy_application_ids": legacy,
            "application_support": application_support_contract(applications),
            "ai_models": tuple(
                model["id"]
                for workload in self.catalog["workloads"]
                for model in workload.get("models", [])
            ),
        }
        templates = {
            path.stem: json.loads(path.read_text(encoding="utf-8"))
            for path in sorted(BENCHMARK_CONFIGS.glob("*.json"))
        }
        self.assertTrue(templates)
        for name, request in templates.items():
            with self.subTest(template=name):
                self.assertEqual(validate_run_request(request, **common), "")

        for source in ("hsb", "v4l2"):
            single = templates[f"physical-{source}-single"]
            distributed = templates[f"physical-{source}-distributed"]
            self.assertEqual(
                {key: value for key, value in single.items() if key != "application_id"},
                {key: value for key, value in distributed.items() if key != "application_id"},
            )
        v4l2 = templates["physical-v4l2-single"]
        self.assertEqual(v4l2["video_format"], DEFAULT_V4L2_MODE["fourcc"])
        self.assertEqual(v4l2["video_width"], DEFAULT_V4L2_MODE["width"])
        self.assertEqual(v4l2["video_height"], DEFAULT_V4L2_MODE["height"])
        self.assertEqual(float(v4l2["video_fps"]), DEFAULT_V4L2_MODE["fps"])

    def test_validator_rejects_unsupported_metric_kind(self):
        candidate = copy.deepcopy(self.catalog)
        candidate["metrics"][0]["kind"] = "banana"
        with self.assertRaisesRegex(
                ValueError, r"metric 'photon_to_memory' has unsupported kind 'banana'"):
            descriptor_catalog.validate_catalog(candidate)

    def test_validator_rejects_unknown_source_factory_and_probe_adapters(self):
        for field, value, message in (
                ("factory_id", "banana", "unsupported factory_id 'banana'"),
                ("probe_adapter", "banana", "unsupported probe_adapter 'banana'")):
            with self.subTest(field=field):
                candidate = copy.deepcopy(self.catalog)
                candidate["sources"][0][field] = value
                with self.assertRaisesRegex(ValueError, message):
                    descriptor_catalog.validate_catalog(candidate)

    def test_validator_rejects_incomplete_application_execution_contracts(self):
        expected = {
            "binary": "invalid binary",
            "roles": "invalid roles",
            "required_capabilities": "invalid required_capabilities",
            "smoke_scenarios": "invalid smoke_scenarios",
        }
        for field, message in expected.items():
            with self.subTest(field=field):
                candidate = copy.deepcopy(self.catalog)
                candidate["applications"][0].pop(field)
                with self.assertRaisesRegex(ValueError, message):
                    descriptor_catalog.validate_catalog(candidate)

    def test_validator_rejects_unsupported_source_transport_and_setting_shapes(self):
        candidate = copy.deepcopy(self.catalog)
        candidate["sources"][0]["transports"].append("banana")
        with self.assertRaisesRegex(ValueError, "unsupported/malformed transports"):
            descriptor_catalog.validate_catalog(candidate)

        candidate = copy.deepcopy(self.catalog)
        candidate["sources"][0]["settings"][0]["type"] = "banana"
        with self.assertRaisesRegex(ValueError, "unsupported/malformed settings"):
            descriptor_catalog.validate_catalog(candidate)

    def test_application_references_resolve(self):
        sources = {item["id"] for item in self.catalog["sources"]}
        workloads = {item["id"] for item in self.catalog["workloads"]}
        metrics = {item["id"] for item in self.catalog["metrics"]}
        for app in self.catalog["applications"]:
            self.assertLessEqual(set(app["source_ids"]), sources, app["id"])
            self.assertLessEqual(set(app["workload_ids"]), workloads, app["id"])
            self.assertLessEqual(set(app["metric_ids"]), metrics, app["id"])

    def test_defaults_resolve_to_declared_application_and_model(self):
        applications = {item["id"]: item for item in self.catalog["applications"]}
        default_app = applications[self.catalog["default_application_id"]]
        self.assertEqual(default_app["topology"], "single-process")
        for workload in self.catalog["workloads"]:
            if "default_model_id" in workload:
                self.assertIn(workload["default_model_id"],
                              {model["id"] for model in workload["models"]})

    def test_qualified_platforms_match_reviewed_runtime_families(self):
        qualified = {
            item["id"]: item["label"] for item in self.catalog["platforms"]
            if item.get("qualification") == "qualified"
        }
        reviewed = {slug: family.label for slug, family in platform_profile.FAMILIES.items()}
        self.assertEqual(qualified, reviewed)

        catalog_profiles = {
            item["id"]: item["build_profile"] for item in self.catalog["platforms"]
            if item.get("qualification") == "qualified"
        }
        self.assertEqual(set(catalog_profiles), set(platform_profile.FAMILIES))
        for slug, family in platform_profile.FAMILIES.items():
            with self.subTest(platform=slug):
                self.assertEqual(catalog_profiles[slug]["engine_target"], family.engine_arch)

        unknown = [item for item in self.catalog["platforms"] if item["id"] == "unknown"]
        self.assertEqual(len(unknown), 1)
        self.assertEqual(unknown[0]["qualification"], "experimental")
        self.assertNotIn("unknown", platform_profile.FAMILIES)
        self.assertIsNotNone(platform_profile.UNKNOWN_FAMILY)

    def test_metric_wire_ids_and_pipeline_metadata_are_unique(self):
        metrics = self.catalog["metrics"]
        wire_ids = [item["wire_id"] for item in metrics]
        self.assertEqual(len(wire_ids), len(set(wire_ids)))
        pipeline = [m for m in metrics if m.get("kind") == "span" and
                    m.get("ui_group") in {"primary", "technical", "pipeline"}]
        self.assertGreaterEqual(len(pipeline), 7)
        self.assertTrue(all(m.get("ui_key") and m.get("state_field") for m in pipeline))
        self.assertEqual(len({m["ui_key"] for m in pipeline}), len(pipeline))
        self.assertTrue(all(re.fullmatch(r"[A-Za-z0-9]+", m["ui_key"]) for m in pipeline))
        self.assertTrue(all(re.fullmatch(r"#[0-9A-Fa-f]{6}", m["ui_color"]) for m in pipeline))

    def test_source_timestamp_and_sensor_readout_qualification_are_explicit(self):
        metrics = {metric["id"]: metric for metric in self.catalog["metrics"]}
        source = metrics["photon_to_memory"]
        self.assertEqual(source["label"], "Source to Memory")
        self.assertEqual(source["clock_domain"], "source-to-host")
        self.assertNotIn("photon", " ".join((source["label"], source["chart_label"],
                                               source["ui_subtitle"])).lower())
        self.assertEqual(source["source_qualification"]["hsb"]["status"], "experimental")
        self.assertEqual(source["source_qualification"]["v4l2"]["status"], "unavailable")
        self.assertEqual(source["source_qualification"]["synthetic"]["status"],
                         "comparison-grade")
        self.assertIn("does not", source["source_qualification"]["hsb"]["reason"])
        self.assertIn("missing_split_timestamp",
                      source["source_validity"]["hsb"]["invalid_diagnostics"])
        self.assertNotIn("negative_source_to_memory",
                         source["source_validity"]["hsb"]["invalid_diagnostics"])
        self.assertNotIn("negative_post_receiver_segment",
                         source["source_validity"]["hsb"]["invalid_diagnostics"])
        self.assertEqual(set(source["source_validity"]["hsb"]["informational_diagnostics"]), {
            "cross_clock_source_after_receiver", "cross_clock_metadata_after_receiver"})

        readout = metrics["sensor_readout"]
        self.assertEqual(readout["state_field"], "readout")
        self.assertEqual(readout["source_qualification"]["hsb"]["status"],
                         "comparison-grade")
        self.assertEqual(readout["source_qualification"]["v4l2"]["status"], "unavailable")
        self.assertEqual(readout["source_qualification"]["synthetic"]["status"], "unavailable")
        for app in self.catalog["applications"]:
            if app["runner_adapter"] == "host-span-artifact":
                continue
            self.assertIn("sensor_readout", app["metric_ids"])

        prep = metrics["frame_preparation"]
        self.assertEqual(prep["transport_qualification"]["coe"]["status"], "experimental")
        self.assertIn("boundary", prep["transport_qualification"]["coe"]["reason"])

        host_path = metrics["critical_host_path"]
        self.assertEqual(host_path["deadline_role"], "host_path")
        self.assertEqual(host_path["derived_from"], ["frame_preparation", "critical_compute"])
        self.assertEqual(host_path["transport_qualification"]["coe"]["status"],
                         "experimental")
        self.assertIn("complete host path",
                      host_path["transport_qualification"]["coe"]["reason"])
        self.assertIn("must not be compared",
                      host_path["transport_qualification"]["coe"]["reason"])
        self.assertNotIn("default_qualification", host_path)
        self.assertFalse(host_path.get("diagnostic_only", False))
        for metric_id in ("frame_preparation", "critical_compute"):
            component = metrics[metric_id]
            self.assertTrue(component["diagnostic_only"])
            self.assertEqual(component["default_qualification"]["status"], "experimental")
        ai = metrics["ai_workload"]
        self.assertEqual(ai["topology_qualification"]["distributed"]["status"],
                         "experimental")
        self.assertIn("UCXX", ai["topology_qualification"]["distributed"]["reason"])

    def test_metric_qualification_extensions_fail_closed(self):
        cases = []
        malformed = copy.deepcopy(self.catalog)
        next(m for m in malformed["metrics"] if m["id"] == "frame_preparation")[
            "default_qualification"]["status"] = "qualified-ish"
        cases.append((malformed, "invalid qualification policy"))

        malformed = copy.deepcopy(self.catalog)
        next(m for m in malformed["metrics"] if m["id"] == "ai_workload")[
            "topology_qualification"] = {"banana": {
                "status": "experimental", "interpretation": "x", "reason": "x"}}
        cases.append((malformed, "invalid topology_qualification keys"))

        malformed = copy.deepcopy(self.catalog)
        malformed["metrics"].append({
            "id": "unsupported_counter", "wire_id": 99, "label": "No",
            "kind": "counter", "unit": "frames", "clock_domain": "none",
            "aggregations": ["sum"], "ui_group": "quality",
        })
        cases.append((malformed, "unsupported kind"))

        malformed = copy.deepcopy(self.catalog)
        next(m for m in malformed["metrics"] if m["id"] == "critical_host_path").pop(
            "deadline_role")
        cases.append((malformed, "exactly one host-path deadline metric"))

        for candidate, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                descriptor_catalog.validate_catalog(candidate)

    def test_page_uses_the_server_validated_catalog_without_a_generated_copy(self):
        html = INDEX.read_text(encoding="utf-8")
        self.assertIn("Object.freeze(__CATALOG_JSON__)", html)
        self.assertFalse((ROOT / "dashboard/web/js/catalog.generated.js").exists())

        class Response:
            wfile = io.BytesIO()

            def send_response(self, _status):
                pass

            def send_header(self, _name, _value):
                pass

            def end_headers(self):
                pass

        response = Response()
        server.Handler._serve_page(response)
        served = response.wfile.getvalue().decode("utf-8")
        self.assertNotIn("__CATALOG_JSON__", served)
        match = re.search(
            r"globalThis\.DETERMINISM_CATALOG = Object\.freeze\((.*?)\);", served,
        )
        self.assertIsNotNone(match)
        injected = json.loads(match.group(1))
        self.assertEqual(injected["catalog_id"], self.catalog["catalog_id"])
        self.assertEqual(injected["applications"], self.catalog["applications"])

    def test_dashboard_has_no_network_runtime_asset(self):
        html = INDEX.read_text(encoding="utf-8")
        self.assertNotRegex(html, r"(?:src|href)=[\"']https?://")
        self.assertIn('href="vendor/uplot/uPlot.min.css"', html)
        scripts = re.findall(r'<script\s+src="([^"]+)"', html)
        self.assertNotIn("js/catalog.generated.js", scripts)
        self.assertIn("js/core.js", scripts)
        for asset in ("uPlot.iife.min.js", "uPlot.min.css", "LICENSE.txt"):
            self.assertTrue((ROOT / "dashboard" / "web" / "vendor" / "uplot" / asset).is_file())

    def test_browser_has_no_host_id_capability_table(self):
        source = CORE.read_text(encoding="utf-8")
        self.assertNotIn("HOST_CAPS", source)
        self.assertNotIn("MEASURED_GPU_INDEX", source)
        self.assertIn("p.capabilities", source)
        self.assertIn("p.nvsmi_index", source)

    def test_pipeline_metric_rows_and_plots_are_descriptor_driven(self):
        core = CORE.read_text(encoding="utf-8")
        pane = (ROOT / "dashboard/web/js/pane.js").read_text(encoding="utf-8")
        charts = (ROOT / "dashboard/web/js/charts.js").read_text(encoding="utf-8")
        self.assertIn('MEASURES.map(metric => mkRow(hostId, metric))', core)
        self.assertIn("for (const metric of MEASURES)", pane)
        self.assertIn("for (const metric of MEASURES)", charts)
        for legacy in ("plotT", "plotC", "plotP", "plotA", "histT", "histC", "histP", "histA"):
            self.assertNotIn(legacy, core + pane + charts)

    def test_engine_build_dependencies_are_immutable(self):
        lock = json.loads(DEPENDENCY_LOCK.read_text(encoding="utf-8"))
        self.assertEqual(lock["schema_version"], 1)
        self.assertRegex(lock["container"]["source_revision"], r"^[0-9a-f]{40}$")
        for dependency in lock["repositories"].values():
            self.assertRegex(dependency["revision"], r"^[0-9a-f]{40}$")
        for model in lock["models"].values():
            self.assertRegex(model["revision"], r"^[0-9a-f]{40}$")
        constraints = (ROOT / lock["python_constraints"]).read_text(encoding="utf-8")
        requirements = [line for line in constraints.splitlines() if line and not line.startswith("#")]
        self.assertTrue(requirements)
        self.assertTrue(all(re.fullmatch(r"[A-Za-z0-9_.-]+==[^=\s]+", line) for line in requirements))
        for script_name in ("build_engine.sh", "build_engine_da3.sh"):
            script = (ROOT / "scripts" / script_name).read_text(encoding="utf-8")
            self.assertIn("dependency-lock.json", script)
            self.assertNotIn("refs/heads/main", script)
            self.assertNotRegex(script, r"git clone(?:\s+--depth\s+1)?\s+https?://")
            self.assertNotIn("resolve/main", script)

    def test_dependency_lock_raw_accessor_preserves_validated_file_bytes(self):
        raw = DEPENDENCY_LOCK.read_bytes()
        self.assertEqual(descriptor_catalog.dependency_lock_bytes(), raw)
        self.assertEqual(descriptor_catalog.dependency_lock(), json.loads(raw))


if __name__ == "__main__":
    unittest.main(verbosity=2)
