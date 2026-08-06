---
name: determinism-lab-start-here
description: Set up a Windows, macOS, or Linux controller and start the local offline Determinism Lab dashboard.
---

# Start a Determinism Lab controller

Interpreter convention: substitute `py -3` on Windows or `python3` on macOS/Linux for every
`<python>` placeholder below. Run `<python> --version` first and require Python 3.11 or newer. A
bare `python` is acceptable only when that exact executable passes the same version check.

Use this skill for a fresh clone, controller health, or dashboard startup. Do not build Holoscan
applications on the controller; measured applications run on NVIDIA Linux targets.

1. Read `README.md`, `docs/controller-setup.md`, and `docs/support-matrix.md`.
2. Verify the exact checkout and all submodules:

   ```text
   git submodule update --init --recursive
   git -C external/hololink lfs pull
   <python> -m labctl --json doctor controller
   ```

3. Stop if any doctor check is false, including pinned Hololink revision/LFS content and the
   reviewed platform catalog. `labctl` never installs controller prerequisites.
4. Start the dashboard with `<python> -m labctl dashboard`; open the printed loopback URL.
5. Confirm browser developer tools show no external network requests. Runtime assets are vendored.
6. Continue with `determinism-lab-onboard` for a device.

OpenSSH aliases, keys, ports, and jump hosts are honored through the user's normal SSH
configuration.

Success means controller doctor is green, the dashboard renders from loopback, the registry is
either empty or contains only this team's devices, and no target has been mutated.
