# Controller setup

The controller serves the web UI and reaches measured NVIDIA Linux devices through key-based
OpenSSH. It does not need CUDA, Docker, Holoscan, Node, Bash, rsync, or pip packages.

In platform-neutral commands, `<python>` means `py -3` on Windows or `python3` on macOS/Linux.
Verify `<python> --version` is Python 3.11 or newer before continuing.

## Common prerequisites

- Python 3.11 or newer
- Git with submodule support, plus Git LFS when the pinned Hololink checkout contains LFS objects
- OpenSSH client
- Current Chromium-, Firefox-, or Safari-family browser
- Authenticated access to the internal repository and target SSH keys

After cloning, initialize the pinned HSB source and run the same doctor on every platform:

```text
git submodule update --init --recursive
git -C external/hololink lfs pull
<python> -m labctl --json doctor controller
```

The doctor must report `python_3_11`, `git`, `ssh`, `dashboard`, `web_ui`, `source`,
`hololink_submodule`, `hololink_revision`, `hololink_lfs`, `operators`, and `platform_catalog` as
true. The revision must match `catalog/dependency-lock.json`; unresolved LFS pointer files fail the
check rather than being deployed as build inputs.

## Windows 11

Use native PowerShell, not WSL, for the supported controller path.

1. Install Python 3.11+ and Git using your managed software channel.
2. Enable/install the Windows OpenSSH Client optional feature if `ssh -V` fails.
3. Clone from PowerShell and use the Python launcher:

   ```text
   py -3 --version
   py -3 -m labctl --json doctor controller
   py -3 -m labctl dashboard
   ```

The server uses `pathlib` containment and reader threads rather than POSIX path separators or
`select()` on subprocess pipes. Do not substitute PuTTY command syntax; configure the Windows
OpenSSH client in `%USERPROFILE%\.ssh\config`.

## macOS

Apple supplies Git and OpenSSH, but the system Python may be absent or too old. Install a managed
Python 3.11+ distribution, then:

```text
python3 -m labctl --json doctor controller
python3 -m labctl dashboard
```

## Linux controller

Install Python 3.11+, Git, and the OpenSSH client through the distribution or managed image. The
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

Start the dashboard, open browser developer tools, reload, and confirm every asset comes from the
printed loopback origin (`localhost` or `127.0.0.1`). uPlot and its license are vendored under
`dashboard/web/vendor/`; no CDN request is part of normal operation.
