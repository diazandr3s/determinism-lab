# Legacy and historical components

This page prevents older research artifacts from being mistaken for the supported field workflow.

| Component/reference | Status | Supported replacement |
|---|---|---|
| `apps/critical_distributed` Holoscan-fragment experiment | Removed; historical | `critical_path_distributed` UCXX roles |
| `ucxx-critical`, `ucxx-ai`, `ucxx-cam`, `ucxx-depth` units | Retired names | `dist-critical`, `dist-ai`, `dist-cam`, `dist-depth` |
| DA2 engine scripts/benchmarks | Research only | `scripts/build_engine_da3.sh` with SMALL/BASE |
| loose benchmark CSV as the sharing contract | Legacy unverified | result bundle ZIP |
| `setup_complete` as full readiness | Compatibility alias only | component `readiness` plus smoke/effective manifest |
| host ID as device identity | Prohibited for history | immutable `device_uuid` |
| `ptp/FINDINGS.md` | Removed path | current documents under `docs/findings/` |

Files under `docs/findings/` are dated experimental evidence. Their index labels current,
superseded, and historical conclusions. A finding can explain a design decision but cannot
override the current CLI, catalog, support matrix, or effective-manifest contract.

