# Controller setup

The controller serves the web UI and reaches measured NVIDIA Linux devices through key-based
OpenSSH. It does not need CUDA, Docker, Holoscan, Node, Bash, rsync, or pip packages at runtime.
Maintainers use Node 22 only for the standalone JavaScript/DOM release tests.

Use Python 3.11, 3.12, 3.13, or 3.14. On Windows choose a supported interpreter explicitly with
`py -3.14`, falling back to `py -3.13`, `py -3.12`, then `py -3.11`; do not use `py -3`, which may
select an unsupported future version. On macOS/Linux, `<python>` means a `python3` whose version is
`>=3.11,<3.15`.

## Common prerequisites

- Python 3.11–3.14
- Git with submodule support, plus Git LFS when the pinned Hololink checkout contains LFS objects
- OpenSSH client
- Current Chromium-, Firefox-, or Safari-family browser
- Authenticated access to the internal repository and target SSH keys

After cloning, inspect the checkout and run doctor before any repair:

```text
git status --short --branch
git submodule status --recursive
<python> -m labctl --json doctor controller
```

When `git lfs` is installed, also run the read-only `git lfs env`; run
`git -C external/hololink lfs status` only when that submodule is initialized. Doctor reports
whether the pinned checkout requires LFS. If submodule or LFS checks fail, preserve the status
output and obtain explicit authority before running the checkout-mutating, potentially networked
repair commands:

```text
git submodule update --init --recursive
git -C external/hololink lfs pull
```

Do not run either repair over local changes without the repository owner's direction.

The doctor must report `python_3_11`, `git`, `ssh`, `dashboard`, `web_ui`, `source`,
`hololink_submodule`, `hololink_revision`, `hololink_lfs`, `operators`, and `platform_catalog` as
true. The revision must match `catalog/dependency-lock.json`; unresolved LFS pointer files fail the
check rather than being deployed as build inputs.

## Windows 11

Use native PowerShell, not WSL, for the supported controller path.

1. Install one supported Python version (3.11–3.14) and Git using your managed software channel.
2. Enable/install the Windows OpenSSH Client optional feature if `ssh -V` fails.
3. Clone from PowerShell and use the Python launcher:

   ```text
   py -3.14 --version
   py -3.14 -m labctl --json doctor controller
   py -3.14 -m labctl dashboard
   ```

   Substitute the installed supported selector in descending order: `-3.13`, `-3.12`, or `-3.11`.

The server uses `pathlib` containment and reader threads rather than POSIX path separators or
`select()` on subprocess pipes. Do not substitute PuTTY command syntax; configure the Windows
OpenSSH client in `%USERPROFILE%\.ssh\config`.

## macOS

Apple supplies Git and OpenSSH, but the system Python may be absent or unsupported. Install a
managed Python 3.11–3.14 distribution, then:

```text
python3 -m labctl --json doctor controller
python3 -m labctl dashboard
```

## Linux controller

Install Python 3.11–3.14, Git, and the OpenSSH client through the distribution or managed image. The
controller itself need not have an NVIDIA GPU.

```text
python3 -m labctl --json doctor controller
python3 -m labctl dashboard
```

## SSH configuration

`labctl` invokes the system `ssh` executable with `BatchMode=yes`. Normal OpenSSH configuration is
the preferred home for keys and network routing:

```text
Host lab-t7000
    HostName 192.0.2.20
    User field
    IdentityFile ~/.ssh/id_ed25519_lab
    Port 22
    ProxyJump lab-bastion
```

Validate it without mutation:

```text
ssh -G lab-t7000
<python> -m labctl doctor target lab-t7000
```

Global `--ssh-config`, `--identity`, `--port`, and `--proxy-jump` options are available when policy
requires command-local settings.

## Offline verification

Run `<python> -m labctl dashboard` in a dedicated foreground terminal. Wait for the printed
loopback URL and verify `<printed-origin>/api/catalog` responds before opening it. Stop with Ctrl-C
and confirm the process exits. An automation agent must retain the exact child-process handle,
poll readiness with a finite deadline, and terminate/wait for that child after a failed start or at
handoff unless the user explicitly asks to keep it running.

Open browser developer tools, reload, and confirm every asset comes from the printed loopback
origin (`localhost` or `127.0.0.1`). uPlot and its license are vendored under
`dashboard/web/vendor/`; no CDN request is part of normal operation. The loopback server assumes a
trusted single-user controller: Origin/session-token checks reduce browser request forgery and DNS
rebinding risk, but are not authentication against another local user or process.

## Setup planning and retries

Plan a first uncached setup as a multi-hour maintenance window, not a live-demo prelude. The
controller needs room for the checkout, submodule/LFS content, and a temporary deployment archive;
the target needs multiple tens of GiB for source generations, the container image, two application
builds, two engines, and results. Actual transfer/build time and storage depend on the selected
platform and cache, so record `df`/doctor evidence for that device instead of treating these broad
planning ranges as qualification criteria.

After a network or build failure, preserve the first error and readiness report, re-run both
doctors, and resume the smallest idempotent stage that failed. Do not delete caches or repeat the
whole onboarding workflow as a first response. Reauthorize network, image replacement, sudo,
legacy workload takeover, or the distinct legacy clock-file takeover separately if retrying would
cross one of those boundaries.
