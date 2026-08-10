---
name: determinism-lab-teardown
description: Safely preview, stop, and remove Determinism Lab-owned services, containers, images, build artifacts, engines, clock locking, or a deployment from a registered NVIDIA Linux target while preserving benchmark results. Use when a colleague asks to tear down, uninstall, clean, reset, or reclaim space on an onboarded device.
---

# Teardown a measured device

Use the typed `labctl teardown` command. Follow `AGENTS.md`; do not replace this workflow with
ad-hoc SSH deletion. The controller checkout and controller-side result bundles are never targets.

## 1. Resolve and preview

Run controller doctor, resolve the registered host, and inspect the dry-run first:

```text
<python> -m labctl --json teardown <host> [selected removal flags]
```

The target must retain its onboarding fingerprint and the deployed root must have the exact
repository ownership marker. Stop on an ownership, symlink, identity, sudo, or inventory failure.
Show the user the target, inventory, exact categories to remove, and what remains.

No removal flags means stop only. Available categories are:

- `--remove-builds`: target CMake/build output;
- `--remove-engines`: generated model engines;
- `--remove-image`: only the immutable image ID recorded in readiness;
- `--remove-clock-service`: the owned service/helper and runtime GPU locks;
- `--remove-deployment`: preserve `results/` in a timestamped sibling directory, then remove the
  owned deployment root.

Do not add `--remove-deployment` when the user wants to run the lab again without onboarding.
Do not remove the registry entry unless the user separately asks to forget the device.

## 2. Explain restoration limits

Clock removal requires `--approve-sudo`. NVIDIA discrete-GPU clock ranges are reset to driver
defaults. Version-1 Thor devfreq evidence does not contain the pre-onboarding min/max bounds, so
the command refuses that cleanup instead of guessing; report that the service was retained and
request manual platform-owner guidance.

Image removal is by exact immutable readiness ID. If another workload uses that image, Docker
will refuse; do not force it. The deployment-root option preserves raw target results, while ZIP,
CSV, JSON, and controller benchmark stores remain on the controller.

## 3. Obtain approval and apply

Treat the dry-run action list as the approval boundary. After explicit approval, repeat the same
flags plus `--apply`; add `--approve-sudo` only if clock cleanup was approved:

```text
<python> -m labctl --json teardown <host> --remove-builds --remove-engines \
  --remove-image --remove-clock-service --approve-sudo --apply
```

The command first uses the existing ownership-checked application stop path, which stops both
topologies and removes only lab-marked containers/MPS. It then performs the selected cleanup under
one device lease. Never use unmarked takeover approval during teardown.

## 4. Verify and hand off

Report the categories removed, preserved-results path if deployment was removed, and any retained
resource with its reason. Re-run a dry-run inventory. If the deployment remains and the user wants
to reuse the device, run the setup skill to rebuild only the removed categories. If deployment was
removed, use the onboarding skill for future use.
