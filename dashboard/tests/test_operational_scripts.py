#!/usr/bin/env python3
"""Host-runnable fail-closed contracts for target setup scripts."""

from __future__ import annotations

import os
import hashlib
import pathlib
import shutil
import subprocess
import tempfile
import textwrap
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[2]


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"),
                     "target shell contracts run only on POSIX controllers with Bash")
class OperationalScriptsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="detlab-ops-")
        self.work = pathlib.Path(self.temp.name)
        self.bin = self.work / "bin"
        self.bin.mkdir()
        self.state = self.work / "state"
        self.boot = self.work / "boot_id"
        self.boot.write_text("11111111-2222-3333-4444-555555555555\n", encoding="utf-8")
        self.log = self.work / "commands.log"
        self._script("id", f'''#!/usr/bin/env bash
if [ "${{1:-}}" = -u ]; then echo 1000; else exec {shutil.which("id")} "$@"; fi
''')
        self._script("sudo", '''#!/usr/bin/env bash
if [ "${1:-}" = -n ]; then shift; fi
exec "$@"
''')
        self._script("flock", "#!/usr/bin/env bash\nexit 0\n")
        self._script("install", '''#!/usr/bin/env bash
args=()
while [ "$#" -gt 0 ]; do
  case "$1" in -o|-g) shift 2 ;; *) args+=("$1"); shift ;; esac
done
exec "$REAL_INSTALL" "${args[@]}"
''')
        self._script("nvidia-smi", '''#!/usr/bin/env bash
echo "$*" >> "$MOCK_COMMAND_LOG"
if [ -n "${MOCK_FAIL_TOKEN:-}" ] && [[ "$*" == *"$MOCK_FAIL_TOKEN"* ]]; then exit 17; fi
if [[ "$*" == *"--query-gpu=index,uuid,name,clocks.current.sm"* ]]; then
  case "${MOCK_GPU_KIND:-rtx}" in
    rtx) echo "0, GPU-11111111-2222-3333-4444-555555555555, NVIDIA RTX PRO 6000 Blackwell, 300" ;;
    thor) echo "0, GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee, NVIDIA Thor iGPU, [N/A]" ;;
    unknown) echo "0, GPU-99999999-8888-7777-6666-555555555555, NVIDIA Unreviewed GPU, 500" ;;
    multi)
      echo "0, GPU-11111111-2222-3333-4444-555555555555, NVIDIA RTX PRO 6000 A, 300"
      echo "1, GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee, NVIDIA RTX PRO 6000 B, 300" ;;
  esac
elif [[ "$*" == *"--query-gpu=persistence_mode"* ]]; then
  echo "${MOCK_PERSISTENCE:-Enabled}"
elif [[ "$*" == *"--query-gpu=index,uuid,name"* ]]; then
  case " $* " in
    *" -i 1 "*) echo "1, GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee, NVIDIA RTX PRO 6000 B" ;;
    *) echo "0, GPU-11111111-2222-3333-4444-555555555555, NVIDIA RTX PRO 6000 Blackwell" ;;
  esac
fi
''')
        self._script("tee", '''#!/usr/bin/env bash
if [ "${MOCK_TEE_MISMATCH:-0}" = 1 ] && [[ "${*: -1}" == */min_freq ]]; then
  read -r ignored
  printf '0\n' > "${*: -1}"
  printf '0\n'
  exit 0
fi
exec "$REAL_TEE" "$@"
''')
        self.env = dict(os.environ)
        self.env.update({
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "DETERMINISM_CLOCK_STATE_DIR": str(self.state),
            "DETERMINISM_BOOT_ID_FILE": str(self.boot),
            "DETERMINISM_GPU_DEVFREQ_ROOT": str(self.work / "no-devfreq"),
            "MOCK_COMMAND_LOG": str(self.log),
            "REAL_TEE": shutil.which("tee") or "/usr/bin/tee",
            "REAL_INSTALL": shutil.which("install") or "/usr/bin/install",
        })

    def tearDown(self):
        self.temp.cleanup()

    def _script(self, name: str, body: str) -> pathlib.Path:
        path = self.bin / name
        path.write_text(textwrap.dedent(body), encoding="utf-8")
        path.chmod(0o755)
        return path

    def run_clock(self, **updates):
        env = dict(self.env)
        env.update({key: str(value) for key, value in updates.items()})
        return subprocess.run(
            ["bash", str(ROOT / "scripts/lock_gpu_clocks.sh")], env=env,
            text=True, capture_output=True, check=False,
        )

    def marker(self) -> pathlib.Path:
        return self.state / "clock-lock-v1.tsv"

    def test_clock_lock_attests_exact_dgpu_and_devfreq_profiles(self):
        result = self.run_clock(MOCK_GPU_KIND="rtx")
        self.assertEqual(result.returncode, 0, result.stderr)
        row = self.marker().read_text(encoding="utf-8").split("\t")
        self.assertEqual((row[2], row[3], row[6], row[7], row[8].strip()),
                         ("nvidia-smi", "0", "rtx-pro-6000-v1", "2325", "13365"))

        devfreq = self.work / "devfreq"
        devfreq.mkdir()
        (devfreq / "min_freq").write_text("0\n", encoding="utf-8")
        (devfreq / "max_freq").write_text("0\n", encoding="utf-8")
        result = self.run_clock(
            MOCK_GPU_KIND="thor", DETERMINISM_GPU_DEVFREQ_ROOT=devfreq,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        row = self.marker().read_text(encoding="utf-8").split("\t")
        self.assertEqual((row[2], row[3], row[6], row[7]),
                         ("devfreq", "0", "thor-1242-v1", "1242"))
        self.assertEqual((devfreq / "min_freq").read_text().strip(), "1242000000")
        self.assertEqual((devfreq / "max_freq").read_text().strip(), "1242000000")

    def test_clock_lock_failures_remove_stale_evidence(self):
        cases = (
            {"MOCK_GPU_KIND": "unknown"},
            {"MOCK_GPU_KIND": "rtx", "MOCK_FAIL_TOKEN": "-lgc"},
            {"MOCK_GPU_KIND": "rtx", "MOCK_PERSISTENCE": "Disabled"},
            {"MOCK_GPU_KIND": "multi", "MOCK_FAIL_TOKEN": "-i 1 -pm"},
        )
        for case in cases:
            with self.subTest(case=case):
                self.state.mkdir(exist_ok=True)
                self.marker().write_text("stale\n", encoding="utf-8")
                result = self.run_clock(**case)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.marker().exists())

        devfreq = self.work / "devfreq-fail"
        devfreq.mkdir()
        (devfreq / "min_freq").write_text("0\n", encoding="utf-8")
        (devfreq / "max_freq").write_text("0\n", encoding="utf-8")
        result = self.run_clock(
            MOCK_GPU_KIND="thor", MOCK_TEE_MISMATCH=1,
            DETERMINISM_GPU_DEVFREQ_ROOT=devfreq,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.marker().exists())

    def _install_nic_mocks(self):
        self._script("ip", '''#!/usr/bin/env bash
if [ "$1 $2 $3" = "-o route show" ]; then
  [ -z "${MOCK_DEFAULT_IFACE:-}" ] || echo "default via 10.0.0.1 dev $MOCK_DEFAULT_IFACE"
elif [ "$1 $2 $3" = "-o route get" ]; then
  echo "$4 dev ${MOCK_ROUTE_IFACE:-hsb0} src 192.168.0.101"
elif [ "$1 $2" = "-br link" ]; then echo "hsb0 UP"
elif [ "$1 $2 $3 $4 $5" = "-o -4 addr show dev" ]; then echo "2: hsb0 inet 192.168.0.101/24 scope global hsb0"
elif [ "$1 $2 $3 $4" = "-o link show dev" ]; then echo "2: hsb0: mtu 4096 state UP"
fi
''')
        self._script("nmcli", '''#!/usr/bin/env bash
echo "$*" >> "$MOCK_COMMAND_LOG"
if [ "$1 $2 $3 $4 $5" = "-t -f NAME con show" ]; then exit 0; fi
if [ "$1 $2 $3 $4 $5" = "-g connection.interface-name con show" ]; then echo hsb0; fi
''')
        self._script("ethtool", '''#!/usr/bin/env bash
if [ "${1:-}" = -T ]; then
  printf 'Capabilities:\n hardware-transmit\n hardware-receive\n hardware-raw-clock\nPTP Hardware Clock: 1\n'
else
  echo "Current hardware settings:"
fi
''')
        self._script("ping", "#!/usr/bin/env bash\nexit 0\n")
        self._script("hostname", "#!/usr/bin/env bash\necho fixture-host\n")
        self._script("systemctl", "#!/usr/bin/env bash\nexit 0\n")
        self._script("journalctl", "#!/usr/bin/env bash\nexit 0\n")

    def test_nic_setup_is_idempotent_local_safe_and_management_guarded(self):
        self._install_nic_mocks()
        net = self.work / "net"
        (net / "hsb0").mkdir(parents=True)
        env = dict(self.env, IFACE="hsb0", DETERMINISM_NET_CLASS_ROOT=str(net),
                   BRIDGE_IP="192.168.0.2", MOCK_ROUTE_IFACE="hsb0")
        env.pop("SSH_CONNECTION", None)  # direct/on-target usage must not trip set -u
        result = subprocess.run(
            ["bash", str(ROOT / "scripts/nic_setup.sh")], env=env,
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        commands = self.log.read_text(encoding="utf-8")
        self.assertIn("ipv4.routes 192.168.0.2/32", commands)
        self.assertNotIn("+ipv4.routes", commands)

        self.log.write_text("", encoding="utf-8")
        env["MOCK_DEFAULT_IFACE"] = "hsb0"
        result = subprocess.run(
            ["bash", str(ROOT / "scripts/nic_setup.sh")], env=env,
            text=True, capture_output=True, check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing management interface", result.stderr)
        self.assertEqual(self.log.read_text(encoding="utf-8"), "")

        for script in ("nic_setup.sh", "install_ptp_service.sh"):
            with self.subTest(script=script):
                omitted = dict(env)
                omitted.pop("BRIDGE_IP", None)
                omitted.pop("CAM_IP", None)
                omitted.pop("HSB_IP", None)
                self.log.write_text("", encoding="utf-8")
                result = subprocess.run(
                    ["bash", str(ROOT / "scripts" / script)], env=omitted,
                    text=True, capture_output=True, check=False,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("BRIDGE_IP", result.stderr)
                self.assertEqual(self.log.read_text(encoding="utf-8"), "")

        env["MOCK_DEFAULT_IFACE"] = ""
        env["BRIDGE_IP"] = "999.1.1.1"
        result = subprocess.run(
            ["bash", str(ROOT / "scripts/nic_setup.sh")], env=env,
            text=True, capture_output=True, check=False,
        )
        self.assertNotEqual(result.returncode, 0)

    def test_ptp_missing_binary_fails_before_any_sudo_mutation(self):
        self._install_nic_mocks()
        net = self.work / "net"
        (net / "hsb0").mkdir(parents=True, exist_ok=True)
        self.log.write_text("", encoding="utf-8")
        env = dict(
            self.env, IFACE="hsb0", DETERMINISM_NET_CLASS_ROOT=str(net),
            BRIDGE_IP="192.168.0.2",
            DETERMINISM_PTP4L_BIN=str(self.work / "missing-ptp4l"),
            DETERMINISM_PHC2SYS_BIN=str(self.work / "missing-phc2sys"),
        )
        result = subprocess.run(
            ["bash", str(ROOT / "scripts/install_ptp_service.sh")], env=env,
            text=True, capture_output=True, check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("linuxptp binary is missing", result.stderr)
        self.assertEqual(self.log.read_text(encoding="utf-8"), "")

    def test_ptp_refuses_invalid_address_and_management_interface_before_mutation(self):
        self._install_nic_mocks()
        net = self.work / "net"
        (net / "hsb0").mkdir(parents=True, exist_ok=True)
        ptp4l = self._script("ptp4l-fixture", "#!/usr/bin/env bash\nexit 0\n")
        phc2sys = self._script("phc2sys-fixture", "#!/usr/bin/env bash\nexit 0\n")
        base = dict(
            self.env, IFACE="hsb0", DETERMINISM_NET_CLASS_ROOT=str(net),
            DETERMINISM_PTP4L_BIN=str(ptp4l), DETERMINISM_PHC2SYS_BIN=str(phc2sys),
        )
        for updates, message in (
            ({"BRIDGE_IP": "999.1.1.1"}, "plain IPv4"),
            ({"BRIDGE_IP": "8.8.8.8", "MOCK_DEFAULT_IFACE": "hsb0"},
             "refusing management interface"),
        ):
            with self.subTest(updates=updates):
                self.log.write_text("", encoding="utf-8")
                env = dict(base, **updates)
                result = subprocess.run(
                    ["bash", str(ROOT / "scripts/install_ptp_service.sh")], env=env,
                    text=True, capture_output=True, check=False,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertEqual(self.log.read_text(encoding="utf-8"), "")

    def _deployed_engine_root(self) -> tuple[pathlib.Path, pathlib.Path, str]:
        """Create the minimal verified deployment root the engine builder accepts."""
        home = self.work / "home"
        root = home / "determinism-lab"
        (root / "scripts").mkdir(parents=True)
        marker = root / "fixture.txt"
        marker.write_text("reviewed\n", encoding="utf-8")
        marker_sha = hashlib.sha256(marker.read_bytes()).hexdigest()
        (root / ".labctl-manifest.sha256").write_text(
            f"{marker_sha}  fixture.txt\n", encoding="utf-8"
        )
        (root / ".labctl-modes").write_text("600  fixture.txt\n", encoding="utf-8")
        content_sha = hashlib.sha256(
            f"600  {marker_sha}  fixture.txt\n".encode()
        ).hexdigest()
        (root / ".labctl-source-provenance").write_text(
            f"CONTENT_MANIFEST_SHA256={content_sha}\n", encoding="utf-8"
        )
        (root / "scripts/run_app.sh").write_text(
            "#!/usr/bin/env bash\necho STOP >> \"$MOCK_COMMAND_LOG\"\nexit 99\n",
            encoding="utf-8",
        )
        (root / "scripts/run_app.sh").chmod(0o755)
        return home, root, content_sha

    def test_engine_state_drift_fails_before_stop_backup_or_build(self):
        home, root, content_sha = self._deployed_engine_root()
        self._script("stat", '''#!/usr/bin/env bash
if [ "${1:-}" = -Lc ] && [ "${2:-}" = %d:%i ]; then echo 7:7; exit 0; fi
exec "$REAL_STAT" "$@"
''')
        image_id = "sha256:" + "c" * 64
        self._script("docker", f'''#!/usr/bin/env bash
echo "$*" >> "$MOCK_COMMAND_LOG"
if [ "${{1:-}} ${{2:-}} ${{3:-}}" = "image inspect --format" ]; then
  echo "{image_id}"
  exit 0
fi
exit 91
''')
        # Both missing artifacts hash A/A. Deliberately bind BASE to a different observation.
        absent_state = hashlib.sha256(b"A\nA\n").hexdigest()
        env = dict(
            self.env,
            HOME=str(home),
            REAL_STAT=shutil.which("stat") or "/usr/bin/stat",
            DETERMINISM_LIFECYCLE_LOCK_FD="9",
            DETERMINISM_BUILD_IMAGE_ID=image_id,
            EXPECTED_CONTENT_MANIFEST_SHA256=content_sha,
            EXPECTED_SMALL_STATE_SHA256=absent_state,
            EXPECTED_BASE_STATE_SHA256="0" * 64,
            VERIFY_ONLY="0",
            GPU_TARGET="dgpu",
            MODELS="DA3-SMALL",
        )
        command = (
            'exec 9>"$HOME/determinism-lab/.labctl-operation.lock"; '
            f'exec bash "{ROOT / "scripts/build_engines_transactional.sh"}"'
        )
        result = subprocess.run(
            ["bash", "-c", command], env=env, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn("engine state changed", result.stderr)
        calls = self.log.read_text(encoding="utf-8")
        self.assertIn("image inspect", calls)
        self.assertNotIn("STOP", calls)
        self.assertNotIn(" run ", f" {calls} ")
        self.assertFalse((root / ".labctl-backups").exists())

    def test_engine_build_measures_the_filesystem_that_receives_the_engines(self):
        # The models store is preserved across deployments and may be mounted from another
        # filesystem. Reporting the deployment root's free space then describes a filesystem the
        # engines never touch: here the root has 180 GiB free and the store has 2 GiB.
        home, root, content_sha = self._deployed_engine_root()
        models = root / "models"
        self._script("stat", '''#!/usr/bin/env bash
if [ "${1:-}" = -Lc ] && [ "${2:-}" = %d:%i ]; then echo 7:7; exit 0; fi
exec "$REAL_STAT" "$@"
''')
        image_id = "sha256:" + "c" * 64
        self._script("docker", f'''#!/usr/bin/env bash
echo "$*" >> "$MOCK_COMMAND_LOG"
if [ "${{1:-}} ${{2:-}} ${{3:-}}" = "image inspect --format" ]; then
  echo "{image_id}"
  exit 0
fi
exit 91
''')
        self._script("df", '''#!/usr/bin/env bash
printf 'Filesystem 1024-blocks Used Available Capacity Mounted-on\n'
case "${*: -1}" in
  "$MOCK_MODELS_DIR"*) printf 'store 209715200 207618048 2097152 99%% /mnt/models\n' ;;
  *) printf 'rootfs 209715200 20971520 188743680 10%% /\n' ;;
esac
''')
        absent_state = hashlib.sha256(b"A\nA\n").hexdigest()
        env = dict(
            self.env,
            HOME=str(home),
            REAL_STAT=shutil.which("stat") or "/usr/bin/stat",
            MOCK_MODELS_DIR=str(models),
            DETERMINISM_LIFECYCLE_LOCK_FD="9",
            DETERMINISM_BUILD_IMAGE_ID=image_id,
            EXPECTED_CONTENT_MANIFEST_SHA256=content_sha,
            EXPECTED_SMALL_STATE_SHA256=absent_state,
            EXPECTED_BASE_STATE_SHA256=absent_state,
            VERIFY_ONLY="0",
            GPU_TARGET="dgpu",
            MODELS="DA3-SMALL",
        )
        command = (
            'exec 9>"$HOME/determinism-lab/.labctl-operation.lock"; '
            f'exec bash "{ROOT / "scripts/build_engines_transactional.sh"}"'
        )
        result = subprocess.run(
            ["bash", "-c", command], env=env, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(f"needs 8.0 GiB free at {models} (filesystem /mnt/models)", result.stderr)
        self.assertIn("2.0 GiB is available", result.stderr)
        calls = self.log.read_text(encoding="utf-8")
        self.assertNotIn("STOP", calls)
        self.assertNotIn(" run ", f" {calls} ")

    def test_engine_build_requires_room_for_a_cross_filesystem_backup(self):
        # Moving the current engines into the backup root is a copy when the store is a separate
        # filesystem, so that copy needs room even though the store itself has plenty.
        home, root, content_sha = self._deployed_engine_root()
        models = root / "models"
        models.mkdir(mode=0o700)
        engine = models / "da3_DA3-SMALL_dgpu.engine"
        engine.write_bytes(b"e" * (3 * 1024 * 1024))
        metadata = models / "da3_DA3-SMALL_dgpu.engine.build.json"
        metadata.write_text("{}\n", encoding="utf-8")
        present_state = hashlib.sha256(
            f"F:{hashlib.sha256(engine.read_bytes()).hexdigest()}\n"
            f"F:{hashlib.sha256(metadata.read_bytes()).hexdigest()}\n".encode()
        ).hexdigest()
        self._script("stat", '''#!/usr/bin/env bash
if [ "${1:-}" = -Lc ] && [ "${2:-}" = %d:%i ]; then echo 7:7; exit 0; fi
exec "$REAL_STAT" "$@"
''')
        image_id = "sha256:" + "c" * 64
        self._script("docker", f'''#!/usr/bin/env bash
echo "$*" >> "$MOCK_COMMAND_LOG"
if [ "${{1:-}} ${{2:-}} ${{3:-}}" = "image inspect --format" ]; then
  echo "{image_id}"
  exit 0
fi
exit 91
''')
        self._script("df", '''#!/usr/bin/env bash
printf 'Filesystem 1024-blocks Used Available Capacity Mounted-on\n'
case "${*: -1}" in
  "$MOCK_MODELS_DIR"*) printf 'store 209715200 20971520 188743680 10%% /mnt/models\n' ;;
  *) printf 'rootfs 209715200 209714176 1024 99%% /\n' ;;
esac
''')
        env = dict(
            self.env,
            HOME=str(home),
            REAL_STAT=shutil.which("stat") or "/usr/bin/stat",
            MOCK_MODELS_DIR=str(models),
            DETERMINISM_LIFECYCLE_LOCK_FD="9",
            DETERMINISM_BUILD_IMAGE_ID=image_id,
            EXPECTED_CONTENT_MANIFEST_SHA256=content_sha,
            EXPECTED_SMALL_STATE_SHA256=present_state,
            EXPECTED_BASE_STATE_SHA256=hashlib.sha256(b"A\nA\n").hexdigest(),
            VERIFY_ONLY="0",
            GPU_TARGET="dgpu",
            MODELS="DA3-SMALL",
        )
        command = (
            'exec 9>"$HOME/determinism-lab/.labctl-operation.lock"; '
            f'exec bash "{ROOT / "scripts/build_engines_transactional.sh"}"'
        )
        result = subprocess.run(
            ["bash", "-c", command], env=env, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("the backup of the current engines needs", result.stderr)
        self.assertIn("(filesystem /)", result.stderr)
        self.assertEqual(engine.stat().st_size, 3 * 1024 * 1024)
        self.assertNotIn("STOP", self.log.read_text(encoding="utf-8"))

    def test_explicit_post_stop_exit_runs_launcher_cleanup(self):
        launcher = (ROOT / "scripts/run_app.sh").read_text(encoding="utf-8")
        cleanup = launcher[
            launcher.index("cleanup_failed_launch() {"):
            launcher.index("acquire_lifecycle_lock() {")
        ]
        marker = self.work / "launch-cleanup.log"
        harness = textwrap.dedent(f'''\
            set -Eeuo pipefail
            {cleanup}
            stop_app() {{
              printf 'application-units\nlab-owned-mps\n' > "$CLEANUP_MARKER"
            }}
            restore_graphical_desktop() {{
              printf 'graphical-desktop-on\n' >> "$CLEANUP_MARKER"
            }}
            trap cleanup_failed_launch ERR EXIT
            exit 23
        ''')
        result = subprocess.run(
            ["bash", "-c", harness], env=dict(self.env, CLEANUP_MARKER=str(marker)),
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertEqual(
            marker.read_text(encoding="utf-8"),
            "application-units\nlab-owned-mps\ngraphical-desktop-on\n",
        )
        self.assertEqual(result.stderr.count("launch failed; removing"), 1)

    def test_run_launcher_stages_and_restores_graphical_desktop(self):
        launcher = (ROOT / "scripts/run_app.sh").read_text(encoding="utf-8")
        self.assertIn('GRAPHICAL_DESKTOP="${GRAPHICAL_DESKTOP:-1}"', launcher)
        self.assertIn("--property=ExecStopPost=/usr/bin/systemctl\\ start\\ gdm", launcher)
        self.assertIn('set_graphical_desktop "$GRAPHICAL_DESKTOP"', launcher)
        stop_case = launcher[launcher.index("  stop)"):launcher.index("  start|restart)")]
        self.assertIn("restore_graphical_desktop", stop_case)
        cleanup = launcher[
            launcher.index("cleanup_failed_launch() {"):
            launcher.index("acquire_lifecycle_lock() {")
        ]
        self.assertIn("restore_graphical_desktop", cleanup)

    def test_viewer_preflight_accepts_private_gdm_authority(self):
        launcher = (ROOT / "scripts/run_app.sh").read_text(encoding="utf-8")
        viewer = launcher[
            launcher.index("# Viewer capability is part of the requested graph"):
            launcher.index("# When either Holoviz viz flag is passed")
        ]
        self.assertIn('sudo -n test -f "$VIZ_XAUTH"', viewer)
        self.assertIn('sudo -n test -r "$VIZ_XAUTH"', viewer)
        self.assertIn('sudo -n -E xhost', viewer)
        self.assertNotIn('if ! [ -f "$VIZ_XAUTH" ]', viewer)


if __name__ == "__main__":
    unittest.main()
