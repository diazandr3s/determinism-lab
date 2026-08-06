#!/usr/bin/env python3
"""Host-runnable release contracts for target-only TensorRT engine builders."""

from __future__ import annotations

import json
import pathlib
import re


ROOT = pathlib.Path(__file__).resolve().parents[1]


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def main() -> None:
    lock = json.loads((ROOT / "catalog/dependency-lock.json").read_text(encoding="utf-8"))
    constraints = (ROOT / "scripts/engine-python-constraints.txt").read_text(encoding="utf-8")
    da2 = (ROOT / "scripts/build_engine.sh").read_text(encoding="utf-8")
    da3 = (ROOT / "scripts/build_engine_da3.sh").read_text(encoding="utf-8")

    require(lock.get("schema_version") == 1, "dependency lock schema is not pinned")
    revisions = [
        lock["container"]["source_revision"],
        *(row["revision"] for row in lock["repositories"].values()),
        *(row["revision"] for row in lock["models"].values()),
    ]
    require(all(re.fullmatch(r"[0-9a-f]{40}", value) for value in revisions),
            "a repository/model revision is not an immutable 40-hex commit")
    pins = [line.strip() for line in constraints.splitlines()
            if line.strip() and not line.lstrip().startswith("#")]
    require(pins and all(re.fullmatch(r"[A-Za-z0-9_.-]+==[^=\s]+", line) for line in pins),
            "engine Python constraints contain an unpinned requirement")
    require("onnx==1.19.1" in pins and "onnxruntime==1.24.4" in pins,
            "engine validator versions do not share the reviewed ONNX IR12 contract")

    for name, script in (("DA2", da2), ("DA3", da3)):
        require("set -euo pipefail" in script, f"{name} builder is not fail-fast")
        require("DETERMINISM_BUILD_IMAGE_ID" in script
                and "^sha256:[0-9a-f]{64}$" in script,
                f"{name} builder accepts an unverified image tag")
        require("CUDA_VISIBLE_DEVICES\" != \"0\"" in script,
                f"{name} builder does not enforce the reviewed CUDA device")
        require("dependency_lock_sha256" in script and "constraints_sha256" in script,
                f"{name} metadata omits locked build-input identities")
        require("engine_sha256" in script and "image_id" in script,
                f"{name} metadata omits engine/image identity")
        require(".candidate.$$" in script and "trtexec --loadEngine" in script,
                f"{name} builder does not serialize then runtime-validate a candidate")
        require('publish_engine_pair "$ENGINE" "$CANDIDATE" "$CANDIDATE_METADATA"' in script,
                f"{name} builder does not publish a verified engine/metadata pair")
        require("rollback_publication" in script and "PUBLISH_IN_PROGRESS" in script
                and '.previous.$$' in script,
                f"{name} builder cannot restore a prior engine after publication failure")
        runtime_probe = script.index('--loadEngine="${CANDIDATE}"')
        publication = script.index(
            'publish_engine_pair "$ENGINE" "$CANDIDATE" "$CANDIDATE_METADATA"'
        )
        require(runtime_probe < publication,
                f"{name} replaces the installed engine before runtime validation")
        require('--loadEngine="${ENGINE}"' not in script,
                f"{name} runtime-validates the published engine instead of the candidate")
        require('verify_engine_pair "$final_engine" "$final_metadata" "$final_engine"' in script,
                f"{name} does not post-verify the published engine/metadata pair")
        require("exit 1" in script, f"{name} builder has no explicit failure exit")

    require('MIN_RES=294' in da3 and 'OPT_RES=714' in da3 and 'MAX_RES=1400' in da3,
            "DA3 field profile does not cover the catalogued range")
    require('DA3-SMALL|DA3-BASE' in da3,
            "DA3 builder permits an unapproved model family")
    require('rm -f -- "${CANDIDATE}"' in da3
            and 'FAILED_MODELS+=("${M}:runtime-validation")' in da3,
            "DA3 runtime failure does not discard the failed candidate")
    require("determinism_lab_ir12_probe" in da3
            and 'assert ort.__version__ == "1.24.4"' in da3
            and "onnx.checker.check_model(m, full_check=True)" in da3
            and "m.ir_version != 12" in da3
            and "m.ir_version = 10" not in da3
            and '"onnxruntime_version": onnxruntime_version' in da3,
            "DA3 IR12 compatibility is not proved and recorded without header rewriting")
    require('verified engine and build metadata already exist' in da2,
            "DA2 builder can accept an existing engine without metadata verification")
    print("PASS engine build provenance and failure contracts")


if __name__ == "__main__":
    main()
