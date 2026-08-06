# Third-party notices

This inventory is for internal distribution and does not replace the complete license texts or
legal review required for an external release.

| Component | Use | License/source note |
|---|---|---|
| NVIDIA Holoscan SDK | target application framework | Distributed separately in the NVIDIA target/container; retain its upstream notices |
| NVIDIA Holoscan Sensor Bridge | Git submodule and target image source | Apache-2.0; pinned revision and local full text at `external/hololink/LICENSE` |
| UCXX send/receive operators | vendored distributed adapter under `external/operators/` | Source files identify Apache-2.0 |
| uPlot | vendored browser charts under `dashboard/web/vendor/uplot/` | MIT; full text is in `LICENSE.txt` beside the files |
| Depth Anything V3 SMALL/BASE and official DA3 code | optional AI antagonist model/code inputs | Apache-2.0 variants only; exact model repositories and revisions are pinned in `catalog/dependency-lock.json` |
| `devin-lai/Depth-Anything-3-Onnx` exporter | target build-time input | Apache-2.0; exact repository revision is pinned in `catalog/dependency-lock.json` |
| Depth Anything V2 Small model and official code | retained legacy research input | Apache-2.0; exact repository/model revision and model SHA-256 are pinned in `catalog/dependency-lock.json` |
| `spacewalk01/depth-anything-tensorrt` exporter | retained legacy DA2 build input | MIT; exact repository revision is pinned in `catalog/dependency-lock.json` |
| CUDA, TensorRT, UCX/UCXX, Docker/runtime packages | target runtime/build dependencies | Distributed separately; governed by their upstream/vendor terms |

DA3 LARGE/GIANT and other non-commercial model variants are not part of the supported field build.
Do not add a dependency or update a vendored artifact without recording its exact version/source,
license, full notice location, and result/build provenance impact here.

Engine `.build.json` files record immutable repositories, revisions, model identities, constraints,
image IDs, and artifact hashes; they are provenance records, not bundled license texts. Anyone
redistributing downloaded model/code artifacts must also carry the applicable upstream license and
notice files under the team's distribution process.
