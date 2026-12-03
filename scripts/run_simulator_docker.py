#!/usr/bin/env python3
"""Plan a pinned Docker PX4/Gazebo SIM run without starting Docker.

The repository already contains a full VTOL acceptance script which executes
Docker.  This companion is intentionally the *planning* boundary: it resolves
the same repository-owned scenario assets, renders a copy/pasteable
``docker run`` command, and records a cleanup command.  It never invokes the
Docker CLI, opens a socket, or creates a container.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from pathlib import Path

if __package__ in {None, ""}:
    _repository_source = Path(__file__).resolve().parents[1] / "src"
    if _repository_source.is_dir() and str(_repository_source) not in sys.path:
        sys.path.insert(0, str(_repository_source))

from multidetect.autonomy.serialization import canonical_sha256
from multidetect.runtime import RuntimeMode
from multidetect.sim_network import sim_docker_network, sim_listen_host, sim_network_mode
from multidetect.simulation import load_runtime_scenario
from multidetect.simulator.cpu import SimulatorCpuIsolation, resolve_cpu_isolation
from multidetect.simulator.delta_tailsitter import select_visual_mesh
from multidetect.simulator.px4_image import DEFAULT_GPU_IMAGE, PINNED_IMAGE, resolve_runtime_image
from multidetect.simulator.runtime_image import verify_gpu_runtime_image
from multidetect.simulator.stack import (
    SimulatorStackError,
    SimulatorStackPorts,
    build_stack_plan,
)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SCENARIO = ROOT / "configs" / "scenarios" / "river_rescue_vtol_001.scenario.json"
CONTAINER_MODEL_ROOT = "/opt/multidetect-gazebo-models"
CONTAINER_RTF_MODEL_ROOT = "/opt/multidetect-rtf-models"
_WIDE_AREA_WORLD_PATTERN = "*_w6km__*"
CONTAINER_WORLD_ROOT = "/opt/px4-gazebo/share/gz/worlds"
CONTAINER_WORLD = f"{CONTAINER_WORLD_ROOT}/default.sdf"
CONTAINER_EXTERNAL_WORLD_ROOT = "/opt/polaris-sim-world-resources"
CONTAINER_IMAGE_MODEL_ROOT = "/opt/px4-gazebo/share/gz/models"
CONTAINER_IMAGE_WORLD_ROOT = CONTAINER_WORLD_ROOT
CONTAINER_SCRIPT_ROOT = "/workspace/scripts"
DEFAULT_GPU_DEVICES = ("0", "1")
DEFAULT_GPU_AVOID = ("2", "3")
# GPUs a SITL launch may use; the workstation owner widens it with MULTIDETECT_SIM_ALLOW_GPUS=0,1,2,3.
ALLOW_GPUS_ENV = "MULTIDETECT_SIM_ALLOW_GPUS"
DEFAULT_ALLOWED_GPUS = ("0", "1")
NVIDIA_EGL_VENDOR_FILE = "/usr/share/glvnd/egl_vendor.d/10_nvidia.json"
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
PX4_LOGGER_MODE_ENV = "MULTIDETECT_PX4_LOGGER_MODE"
PX4_DAEMON_MODE_ENV = "MULTIDETECT_PX4_DAEMON"
PX4_PROFILE_ENV = "MULTIDETECT_PX4_PROFILE"
PX4_AIRFRAME_SET_ENV = "MULTIDETECT_PX4_AIRFRAME_SET"  # "elec": main profile with the BAT2 electrical shadow airframes


def resolve_px4_profile(value: str | None = None) -> str:
    """Resolve the explicitly selectable PX4 parameter/asset profile."""
    profile = os.environ.get(PX4_PROFILE_ENV, "pinned") if value is None else value
    profile = str(profile).strip().lower()
    if profile not in {"pinned", "main"}:
        raise DockerSimulatorPlanError(f"{PX4_PROFILE_ENV} must be pinned or main")
    return profile


def px4_airframe_set(profile: str) -> str:
    """Airframe directory under simulation/px4 for a resolved profile.

    MULTIDETECT_PX4_AIRFRAME_SET=elec selects, for the main profile only, the SITL-only
    ESC electrical shadow pack (BAT2) airframes used by the fwrtl-53afcc82-elec image.
    """
    if profile != "main":
        return "airframes"
    chosen = os.environ.get(PX4_AIRFRAME_SET_ENV, "").strip().lower()
    if chosen not in {"", "elec", "elec-bat1"}:
        raise DockerSimulatorPlanError(f"{PX4_AIRFRAME_SET_ENV} must be unset, elec or elec-bat1")
    return {"": "airframes-main", "elec": "airframes-main-elec", "elec-bat1": "airframes-main-elec-bat1"}[chosen]


def resolve_px4_logger_mode(value: str | None = None) -> str:
    """Resolve and validate the logger setting used by every simulator plan."""
    mode = os.environ.get(PX4_LOGGER_MODE_ENV, "off") if value is None else value
    mode = str(mode).strip().lower()
    if mode not in {"default", "off"}:
        raise DockerSimulatorPlanError(f"{PX4_LOGGER_MODE_ENV} must be default or off")
    return mode


def resolve_px4_daemon_mode(value: str | int | bool | None = None) -> bool:
    """Resolve whether PX4 should run without the interactive ``pxh`` shell."""
    raw = os.environ.get(PX4_DAEMON_MODE_ENV, "1") if value is None else value
    normalized = str(raw).strip().lower()
    if normalized not in {"0", "1"}:
        raise DockerSimulatorPlanError(f"{PX4_DAEMON_MODE_ENV} must be 0 or 1")
    return normalized == "1"


# SIM-only PX4 parameters, applied by rcS from PX4_PARAM_* before
# px4-rc.gzsim starts the simulated sensors.  Without them EKF2's attitude
# drifted from Gazebo's ground truth in banked flight (fixed-wing loiters:
# yaw +3..7 deg, pitch/roll biases absorbed into accel bias):
#
# * The pinned image's Gazebo Harmonic magnetometer applies the vehicle's tilt
#   about the wrong axes (roll and pitch exchanged, i.e. the attitude
#   conjugated by a 90 deg yaw; see PX4's model.sdf note on gz-sim PR #2460).
#   Level it is right; at 15-40 deg of tilt it is 20-40 deg off, and EKF2's
#   3D mag fusion absorbs that into its earth-field and mag-bias states.
#   PX4's own SIM magnetometer (``sensor_mag_sim``: WMM at the ground-truth
#   position rotated by the ground-truth attitude) replaces it.  Both report
#   device id 197388, so the Gazebo one cannot be disabled by calibration
#   priority; Gazebo instead starts from a copy of the image's server.config
#   without the magnetometer system, so the model's sensor never publishes.
# * Gazebo's GNSS and PX4's SIM airspeed have no latency, but the defaults tell
#   EKF2 to expect 110 ms (GNSS) and 100 ms (airspeed).  In a 20+ deg/s turn
#   that mismatch rotates the velocity innovations by a few degrees, which
#   EKF2 turns into a yaw error that outlives the turn.  Real airframes keep
#   their measured delays; these values only describe the simulator.
SIM_SENSOR_PARAMETERS_PINNED = (
    ("SENS_EN_MAGSIM", "1"),
    ("SENS_GPS0_DELAY", "0"),
    ("EKF2_ASP_DELAY", "0"),
)
SIM_SENSOR_PARAMETERS_MAIN = (
    ("SENS_EN_MAGSIM", "1"),
    ("SENS_GNSS0_DELAY", "0"),
    ("EKF2_ASP_DELAY", "0"),
)
SIM_SENSOR_PARAMETERS = SIM_SENSOR_PARAMETERS_PINNED


def sim_sensor_parameters(profile: str | None = None) -> tuple[tuple[str, str], ...]:
    return SIM_SENSOR_PARAMETERS_MAIN if resolve_px4_profile(profile) == "main" else SIM_SENSOR_PARAMETERS_PINNED
IMAGE_SERVER_CONFIG = "/opt/px4-gazebo/share/gz/server.config"
CONTAINER_SERVER_CONFIG = "/tmp/multidetect-gz-server.config"
CONTAINER_RTF_SERVER_CONFIG = "/opt/multidetect-rtf-server.config"
X1_WIND_AIRSPEED_ENV = "MULTIDETECT_X1_WIND_AIRSPEED_PLUGIN"
CONTAINER_X1_PLUGIN_ROOT = "/opt/multidetect-x1-plugins"
CONTAINER_X1_WIND_AIRSPEED = f"{CONTAINER_X1_PLUGIN_ROOT}/libx1_wind_airspeed.so"
_DROP_GAZEBO_MAGNETOMETER = (
    f"sed '/gz-sim-magnetometer-system/d' {IMAGE_SERVER_CONFIG} > {CONTAINER_SERVER_CONFIG}; "
    f"grep -q gz-sim-sensors-system {CONTAINER_SERVER_CONFIG} || exit 71; "
    f"if grep -q gz-sim-magnetometer-system {CONTAINER_SERVER_CONFIG}; then exit 70; fi; "
    f"export GZ_SIM_SERVER_CONFIG_PATH={CONTAINER_SERVER_CONFIG}; "
)
# PX4's px4-rc.gzsim gives Gazebo 30 one-second attempts to load the world.  On
# a loaded host the generated worlds took longer and PX4 exited before sending
# a heartbeat ("Timed out waiting for Gazebo world", six launches on
# 2026-10-19/20).  Allow 180 attempts; fail loudly if the script changed.
PX4_GZSIM_RC = "/opt/px4-gazebo/etc/init.d-posix/px4-rc.gzsim"
GAZEBO_WORLD_ATTEMPTS = 180
_WAIT_LONGER_FOR_GAZEBO = (
    f"sed -i 's/^ATTEMPTS=30$/ATTEMPTS={GAZEBO_WORLD_ATTEMPTS}/' {PX4_GZSIM_RC}; "
    f"grep -q '^ATTEMPTS={GAZEBO_WORLD_ATTEMPTS}$' {PX4_GZSIM_RC} || exit 72; "
)
# A world that declares any <plugin> replaces Gazebo's default systems (physics,
# scene broadcaster, sensors), so the world never becomes ready.  Wind variants
# therefore carry only <wind> plus a gust comment, and the WindEffects system is
# added to the patched server config only when the world carries that comment
# (written by scripts/augment_sim_world.py, also without a gust).  Hand-made
# worlds that merely declare <wind> keep their default dynamics.  Parameters
# follow the gz-sim 8 WindEffects schema (magnitude rise/sin/noise, direction).
# With scaling 1 and a 5 s rise, 6 m/s slid the parked x500 (EKF "no heading
# reference") and flipped it at arming; 0.3 and a 60 s rise let it take off first.
_GUST_COMMENT = "multidetect-wind-gust"
_WIND_EFFECTS_PLUGIN = (
    '<plugin entity_name="*" entity_type="world" filename="gz-sim-wind-effects-system"'
    ' name="gz::sim::systems::WindEffects">'
    "<force_approximation_scaling_factor>0.3</force_approximation_scaling_factor>"
    "<horizontal><magnitude><time_for_rise>60</time_for_rise>"
    "<sin><amplitude_percent>GUST_AMP</amplitude_percent><period>GUST_PERIOD</period></sin>"
    '<noise type="gaussian"><mean>0</mean><stddev>0.0002</stddev></noise></magnitude>'
    "<direction><time_for_rise>30</time_for_rise>"
    "<sin><amplitude>5</amplitude><period>20</period></sin>"
    '<noise type="gaussian"><mean>0</mean><stddev>0.03</stddev></noise></direction>'
    "</horizontal>"
    '<vertical><noise type="gaussian"><mean>0</mean><stddev>0.03</stddev></noise></vertical>'
    "</plugin>"
)
_ENABLE_WIND_EFFECTS = (
    f"if grep -q '{_GUST_COMMENT} amplitude_percent=' {CONTAINER_WORLD}; then "
    "GUST=$(sed -n "
    + shlex.quote(
        rf"s/.*{_GUST_COMMENT} amplitude_percent=\([0-9.]*\) period=\([0-9.]*\).*/\1 \2/p"
    )
    + f" {CONTAINER_WORLD} | head -n 1); "
    "GUST_AMP=${GUST% *}; GUST_PERIOD=${GUST#* }; "
    'test -n "$GUST" || { GUST_AMP=0; GUST_PERIOD=10; }; '
    "sed -i "
    + shlex.quote("s#</plugins>#" + _WIND_EFFECTS_PLUGIN + "</plugins>#")
    + f" {CONTAINER_SERVER_CONFIG}; "
    f'sed -i "s/GUST_AMP/$GUST_AMP/; s/GUST_PERIOD/$GUST_PERIOD/" {CONTAINER_SERVER_CONFIG}; '
    f"grep -q gz-sim-wind-effects-system {CONTAINER_SERVER_CONFIG} || exit 73; "
    "fi; "
)
# Shell prefix every PX4/Gazebo SITL container runs before PX4 starts.
SIM_STARTUP_PATCHES = _DROP_GAZEBO_MAGNETOMETER + _ENABLE_WIND_EFFECTS + _WAIT_LONGER_FOR_GAZEBO


class DockerSimulatorPlanError(RuntimeError):
    """Raised when a Docker SIM command cannot satisfy the isolation contract."""


SimulatorDockerPlanError = DockerSimulatorPlanError


def _path(value: str | Path, *, label: str) -> Path:
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    # Check the user-supplied path before resolving it.  Resolving first would
    # erase the final symlink and make a dangling link indistinguishable from
    # an ordinary path in the isolation gate.
    if candidate.is_symlink():
        raise DockerSimulatorPlanError(f"{label} must not be a symlink: {candidate}")
    return candidate.resolve(strict=False)


def _port(value: int, *, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1024 <= value <= 65535:
        raise DockerSimulatorPlanError(f"{label} must be an integer in 1024..65535")
    if value == 14550:
        raise DockerSimulatorPlanError("UDP 14550 is protected and cannot be used by SIM")
    return value


def _mount(source: Path, target: str) -> str:
    if not source.is_file() and not source.is_dir():
        raise DockerSimulatorPlanError(f"Docker mount source does not exist: {source}")
    return f"type=bind,source={source},target={target},readonly"


def _docker_binary() -> str | None:
    found = shutil.which("docker")
    if found:
        return found
    if sys.platform == "win32":
        candidate = Path(r"C:\Program Files\Docker\Docker\resources\bin\docker.exe")
        return str(candidate) if candidate.is_file() else None
    return None


def _command_has_option(command: tuple[str, ...], option: str, value: str) -> bool:
    """Return whether *command* contains one exact Docker option/value pair."""

    return any(
        token == option and index + 1 < len(command) and command[index + 1] == value
        for index, token in enumerate(command)
    )


def _split_gpu_list(value: str | None, *, label: str) -> tuple[str, ...]:
    """Parse a comma-separated list of non-negative CUDA device ordinals."""

    if value is None or not str(value).strip():
        return ()
    result: list[str] = []
    for raw in str(value).split(","):
        item = raw.strip()
        if not item.isdigit():
            raise DockerSimulatorPlanError(f"{label} must contain only GPU numbers")
        normalized = str(int(item))
        if normalized not in result:
            result.append(normalized)
    return tuple(result)


def _resolve_gpu_selection(
    *,
    gpu_render: bool | None,
    gpu_device: str | int | None,
    gpu_devices: tuple[str, ...] | None,
    worker_index: int,
) -> tuple[bool, str | None, tuple[str, ...]]:
    """Resolve explicit options and environment defaults for one worker."""

    env_selector = os.environ.get("MULTIDETECT_SIM_GPU", "").strip()
    env_devices = os.environ.get("MULTIDETECT_SIM_GPU_DEVICES")
    if gpu_render is None:
        if not env_selector:
            enabled = False
        elif env_selector.lower() in {"0", "false", "no", "off"}:
            enabled = False
        else:
            enabled = True
    else:
        enabled = bool(gpu_render)
    explicit_device = None if gpu_device is None else str(gpu_device).strip()
    if explicit_device:
        if not explicit_device.isdigit():
            raise DockerSimulatorPlanError("gpu_device must be a non-negative GPU number")
        enabled = True
    elif (
        gpu_render in (None, True)
        and env_selector.isdigit()
        and gpu_devices is None
        and not env_devices
    ):
        explicit_device = str(int(env_selector))
        enabled = True
    if isinstance(worker_index, bool) or not isinstance(worker_index, int) or worker_index < 0:
        raise DockerSimulatorPlanError("worker_index must be a non-negative integer")
    if gpu_devices is None:
        configured = _split_gpu_list(
            os.environ.get("MULTIDETECT_SIM_GPU_DEVICES"),
            label="MULTIDETECT_SIM_GPU_DEVICES",
        )
        if not configured:
            configured = DEFAULT_GPU_DEVICES
    else:
        configured = tuple(str(item) for item in gpu_devices)
    configured = _split_gpu_list(",".join(configured), label="gpu_devices")
    avoid = _split_gpu_list(
        os.environ.get("MULTIDETECT_SIM_GPU_AVOID", ",".join(DEFAULT_GPU_AVOID)),
        label="MULTIDETECT_SIM_GPU_AVOID",
    )
    if not configured:
        raise DockerSimulatorPlanError("gpu_devices must contain at least one GPU")
    allowed = set(_split_gpu_list(os.environ.get(ALLOW_GPUS_ENV), label=ALLOW_GPUS_ENV) or DEFAULT_ALLOWED_GPUS)
    if enabled and (
        any(device not in allowed for device in configured)
        or (explicit_device is not None and explicit_device not in allowed)
    ):
        raise DockerSimulatorPlanError(
            f"Workstation SITL permits only GPU{'/'.join(sorted(allowed))}; other devices are forbidden "
            f"(widen with {ALLOW_GPUS_ENV})"
        )
    if not enabled:
        # CPU execution must not depend on a later ambient GPU avoidance policy.
        return False, None, configured
    if explicit_device is None:
        candidates = tuple(device for device in configured if device not in avoid)
        if not candidates:
            raise DockerSimulatorPlanError("gpu_devices is empty after applying gpu avoid list")
        explicit_device = candidates[worker_index % len(candidates)]
    return enabled, explicit_device if enabled else None, configured


def gpu_assignment_for_worker(worker_index: int) -> str | None:
    """Return the configured GPU for a worker slot, or ``None`` if disabled."""

    enabled, device, _devices = _resolve_gpu_selection(
        gpu_render=None,
        gpu_device=None,
        gpu_devices=None,
        worker_index=worker_index,
    )
    return device if enabled else None


@dataclass(frozen=True, slots=True)
class DockerSimulatorPlan:
    """Hash-bound Docker command and cleanup evidence; no process is started."""

    scenario_id: str
    scenario_manifest_hash: str
    stack_plan_sha256: str
    image: str
    container_name: str
    repository_root: Path
    model_root: Path
    world_path: Path
    scripts_root: Path
    dem_path: Path
    terrain_dem_sha256: str
    host_control_port: int
    host_telemetry_port: int
    command: tuple[str, ...]
    cleanup_commands: tuple[tuple[str, ...], ...]
    docker_executable: str | None
    dry_run: bool = True
    # The fields below make the container-side vehicle/asset contract
    # explicit.  They are appended so callers using the original planner
    # constructor remain source-compatible.
    vehicle_model: str = ""
    model_name: str = ""
    airframe_profile_id: str = ""
    environment: tuple[tuple[str, str], ...] = ()
    container_network_mode: str = "bridge"
    # Retain the resolved asset bundle for the acceptance companion.  This
    # field is intentionally outside the canonical parity source list; it is
    # a planner-to-capture compatibility bridge, not a second hash contract.
    assets: object | None = None
    # Explicit provenance hashes keep the acceptance companion independent of
    # the internal StackAssets object while preserving the exact asset bundle
    # resolved by build_stack_plan.
    world_sdf_sha256: str = ""
    vehicle_model_sha256: str = ""
    vehicle_config_sha256: str = ""
    stack_assets_sha256: str = ""
    model_root_assets_sha256: str = ""
    # Resolved Fuel model cache bind-mounted read-only, or None when absent.
    fuel_resolved_root: Path | None = None
    # Optional isolated model root for a local RTF experiment variant.
    rtf_model_root: Path | None = None
    rtf_model_root_sha256: str = ""
    rtf_server_config: Path | None = None
    rtf_server_config_sha256: str = ""
    x1_wind_airspeed: Path | None = None
    x1_wind_airspeed_sha256: str = ""
    external_world_sdf: bool = False
    external_world_resource_root: Path | None = None
    gpu_render: bool = False
    gpu_device: str | None = None
    gpu_devices: tuple[str, ...] = ()
    worker_index: int = 0
    cpu_isolation: SimulatorCpuIsolation | None = None
    custom_airframe_path: Path | None = None
    custom_airframe_sha256: str = ""
    base_airframe_path: Path | None = None
    base_airframe_sha256: str = ""
    px4_profile: str = "pinned"
    staged_model_sdf: Path | None = None
    staged_model_sha256: str = ""
    requested_image: str | None = None
    runtime_image_verification: dict | None = None

    @property
    def command_text(self) -> str:
        # The generated argv is shell-safe for the repository's ordinary
        # Windows paths; JSON evidence remains the canonical machine form.
        return " ".join(_quote(token) for token in self.command)

    @property
    def cap_drop_all(self) -> bool:
        return _command_has_option(self.command, "--cap-drop", "ALL")

    @property
    def no_new_privileges(self) -> bool:
        return _command_has_option(
            self.command,
            "--security-opt",
            "no-new-privileges:true",
        )

    @property
    def container_security_gate_passed(self) -> bool:
        return self.cap_drop_all and self.no_new_privileges

    @property
    def evidence_hash(self) -> str:
        return canonical_sha256(self.to_mapping())

    def to_mapping(self) -> dict[str, object]:
        cap_drop_all = self.cap_drop_all
        no_new_privileges = self.no_new_privileges
        container_security_gate_passed = self.container_security_gate_passed
        document = {
            "schema_version": 1,
            "event": "simulator_docker_plan",
            "scenario_id": self.scenario_id,
            "scenario_manifest_hash": self.scenario_manifest_hash,
            "stack_plan_sha256": self.stack_plan_sha256,
            "image": self.image,
            "container_name": self.container_name,
            "repository_root": str(self.repository_root),
            "mounts": {
                "model_root": {
                    "host": str(self.model_root),
                    "container": CONTAINER_MODEL_ROOT,
                    "readonly": True,
                },
                "world": {
                    "host": str(self.world_path),
                    "container": CONTAINER_WORLD,
                    "host_root": str(self.world_path.parent),
                    "container_root": CONTAINER_WORLD_ROOT,
                    "external": self.external_world_sdf,
                    "readonly": True,
                },
                **(
                    {
                        "external_world_resources": {
                            "host": str(self.external_world_resource_root),
                            "container": CONTAINER_EXTERNAL_WORLD_ROOT,
                            "readonly": True,
                        }
                    }
                    if self.external_world_resource_root
                    else {}
                ),
                "scripts": {
                    "host": str(self.scripts_root),
                    "container": CONTAINER_SCRIPT_ROOT,
                    "readonly": True,
                },
            },
            "host_inputs": {
                "terrain_dem": {
                    "host": str(self.dem_path),
                    "sha256": self.terrain_dem_sha256,
                    "readonly": True,
                    "mounted_in_container": False,
                    "consumer": "gazebo_sensor_telemetry_provider",
                },
            },
            "vehicle": {
                "model": self.vehicle_model,
                "model_name": self.model_name,
                "airframe_profile_id": self.airframe_profile_id,
            },
            "px4_profile": self.px4_profile,
            "required_sim_parameters": [
                {"name": name, "value": value}
                for name, value in sim_sensor_parameters(self.px4_profile)
            ],
            "environment": dict(self.environment),
            "px4_logger_mode": dict(self.environment).get(PX4_LOGGER_MODE_ENV, "off"),
            "px4_daemon_mode": dict(self.environment).get(PX4_DAEMON_MODE_ENV, "1") == "1",
            "requested_image": self.requested_image or self.image,
            "image_identity_status": "content_verified" if self.runtime_image_verification else "planned_reference",
            "runtime_image_verification": self.runtime_image_verification,
            "gpu_render": self.gpu_render,
            "gpu_device": self.gpu_device,
            "gpu_devices": list(self.gpu_devices),
            "worker_index": self.worker_index,
            **({"cpu_isolation": self.cpu_isolation.to_mapping()} if self.cpu_isolation else {}),
            "container_network_mode": self.container_network_mode,
            "container_security": {
                "cap_drop_all": cap_drop_all,
                "no_new_privileges": no_new_privileges,
                "gate_passed": container_security_gate_passed,
            },
            "ports": {
                "control": {
                    "host": self.host_control_port,
                    "container": self.host_control_port,
                    "protocol": "udp",
                    "host_ip": "127.0.0.1",
                },
                "telemetry": {
                    "host": self.host_telemetry_port,
                    # Telemetry is emitted by PX4 towards the host target.  It
                    # is deliberately not a published container port: Docker
                    # Desktop's UDP proxy can hairpin a same-port publication
                    # back into the container and drop the host-bound stream.
                    "container": self.host_telemetry_port,
                    "protocol": "udp",
                    "host_ip": "127.0.0.1",
                    "direction": "container_to_host",
                    "publication": "outbound_only",
                    "published": False,
                },
                "protected_udp_14550_used": False,
                # ``loopback_only`` refers to the host-published boundary.
                # Docker Desktop necessarily uses a bridge-side
                # host.docker.internal target for container -> host telemetry;
                # that distinction is recorded instead of silently calling
                # the bridge address a literal loopback endpoint.
                "loopback_only": True,
                "host_loopback_only": True,
                "container_target": "host.docker.internal",
                "container_target_is_loopback": False,
            },
            "command": list(self.command),
            "command_text": self.command_text,
            "cleanup_commands": [list(item) for item in self.cleanup_commands],
            "docker_executable": self.docker_executable,
            "dry_run": self.dry_run,
            "external_processes_started": False,
            "external_io_opened": False,
            "truth_free": True,
            "validation": {
                "gate_passed": container_security_gate_passed,
                "image_pinned": _is_pinned_image(self.image),
                "mounts_readonly": True,
                "terrain_dem_hash_bound": True,
                "ports_loopback_only": True,
                "telemetry_port_published": False,
                "container_bridge_target_explicit": True,
                "protected_port_untouched": True,
                "cleanup_present": bool(self.cleanup_commands),
                "docker_invoked": False,
                "cap_drop_all": cap_drop_all,
                "no_new_privileges": no_new_privileges,
                "container_security_gate_passed": container_security_gate_passed,
            },
        }
        if self.container_network_mode == "host":
            ports = document["ports"]
            ports["control"]["published"] = False
            ports["telemetry"]["publication"] = "host_network"
            ports["container_target"] = "127.0.0.1"
            ports["container_target_is_loopback"] = True
            document["validation"]["container_bridge_target_explicit"] = False
        if self.custom_airframe_path is not None:
            document["mounts"]["custom_airframe"] = {
                "host": str(self.custom_airframe_path),
                "container": (
                    f"/opt/px4-gazebo/etc/init.d-posix/airframes/{self.custom_airframe_path.name}"
                ),
                "readonly": True,
                "sha256": self.custom_airframe_sha256,
            }
        if self.base_airframe_path is not None:
            document["mounts"]["base_airframe"] = {
                "host": str(self.base_airframe_path),
                "container": (
                    f"/opt/px4-gazebo/etc/init.d-posix/airframes/{self.base_airframe_path.name}"
                ),
                "readonly": True,
                "sha256": self.base_airframe_sha256,
            }
        if self.staged_model_sdf is not None:
            document["mounts"]["cad_model_sdf"] = {
                "host": str(self.staged_model_sdf),
                "container": f"{CONTAINER_MODEL_ROOT}/delta_tailsitter/model.sdf",
                "readonly": True,
                "sha256": self.staged_model_sha256,
            }
        if self.rtf_model_root is not None:
            document["mounts"]["rtf_model_overlay"] = {
                "host": str(self.rtf_model_root),
                "container": CONTAINER_RTF_MODEL_ROOT,
                "readonly": True,
                "sha256": self.rtf_model_root_sha256,
            }
        if self.rtf_server_config is not None:
            document["mounts"]["rtf_server_config"] = {
                "host": str(self.rtf_server_config),
                "container": CONTAINER_RTF_SERVER_CONFIG,
                "readonly": True,
                "sha256": self.rtf_server_config_sha256,
            }
        if self.x1_wind_airspeed is not None:
            document["mounts"]["x1_wind_airspeed"] = {
                "host": str(self.x1_wind_airspeed),
                "container": CONTAINER_X1_WIND_AIRSPEED,
                "readonly": True,
                "sha256": self.x1_wind_airspeed_sha256,
            }
        return document

    def to_mapping_with_hash(self) -> dict[str, object]:
        result = self.to_mapping()
        result["sha256"] = self.evidence_hash
        return result

    @property
    def evidence(self) -> dict[str, object]:
        return self.to_mapping_with_hash()

    def write_json(self, path: str | Path) -> Path:
        target = _path(path, label="evidence path")
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.tmp")
        temporary.write_text(
            json.dumps(self.to_mapping_with_hash(), ensure_ascii=False, indent=2, sort_keys=True)
            + "\n",
            encoding="utf-8",
        )
        temporary.replace(target)
        return target


def freeze_runtime_plan(plan: DockerSimulatorPlan, *, docker: str | None = None, runner=None) -> DockerSimulatorPlan:
    """Launch boundary: validate the default's content and eliminate tag races.

    Pure build_docker_simulator_plan stays offline. Every repository execution
    seam calls this before docker run. Explicit A/B overrides remain explicit.
    """
    if plan.image != DEFAULT_GPU_IMAGE:
        return plan
    receipt = verify_gpu_runtime_image(plan.image, docker=docker or plan.docker_executable or "docker", runner=runner)
    command = list(plan.command)
    if command.count(plan.image) != 1:
        raise DockerSimulatorPlanError("Runtime image is ambiguous in Docker argv")
    command[command.index(plan.image)] = receipt["image_id"]
    return replace(plan, image=receipt["image_id"], command=tuple(command),
                   requested_image=plan.image, runtime_image_verification=receipt)


def _is_pinned_image(image: str) -> bool:
    # Docker also accepts a complete immutable local image ID. It is distinct
    # from a registry manifest digest, which still requires the repository.
    return bool(re.fullmatch(r"(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@)?sha256:[0-9a-f]{64}", image))


def _is_local_gpu_image(image: str) -> bool:
    return bool(re.fullmatch(r"multidetect/px4-sitl-gazebo:[A-Za-z0-9_.-]+", image))


def _quote(value: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_./:@=+,-]+", value):
        return value
    return '"' + value.replace('"', '\\"') + '"'


def _directory_assets_sha256(root: Path) -> str:
    files = []
    for path in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        if path.is_symlink():
            raise DockerSimulatorPlanError(f"RTF model asset must not be a symlink: {path}")
        if path.is_file():
            files.append(
                {
                    "path": path.relative_to(root).as_posix(),
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "size_bytes": path.stat().st_size,
                }
            )
    if not files:
        raise DockerSimulatorPlanError(f"RTF model root is empty: {root}")
    return canonical_sha256({"schema_version": 1, "files": files})


def _resolve_rtf_model_root(root: Path, world_path: Path) -> Path | None:
    configured = os.environ.get("MULTIDETECT_RTF_MODEL_ROOT", "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        model_root = _path(
            candidate if candidate.is_absolute() else root / candidate,
            label="MULTIDETECT_RTF_MODEL_ROOT",
        )
    elif fnmatchcase(world_path.stem, _WIDE_AREA_WORLD_PATTERN):
        model_root = _path(
            root / "simulation" / "gazebo" / "models-wide-area",
            label="default wide-area RTF model root",
        )
    else:
        return None
    if not model_root.is_dir():
        label = (
            "MULTIDETECT_RTF_MODEL_ROOT"
            if configured
            else "default wide-area RTF model root"
        )
        raise DockerSimulatorPlanError(f"{label} is not a directory: {model_root}")
    return model_root


def _resolve_rtf_server_config(root: Path, world_path: Path) -> Path | None:
    configured = os.environ.get("MULTIDETECT_RTF_SERVER_CONFIG", "").strip()
    if configured:
        label = "MULTIDETECT_RTF_SERVER_CONFIG"
        candidate = root / Path(configured).expanduser()
    elif fnmatchcase(world_path.stem, _WIDE_AREA_WORLD_PATTERN):
        label = "default wide-area RTF server config"
        candidate = root / "simulation" / "gazebo" / "server-wide-area.config"
    else:
        return None
    server_config = _path(candidate, label=label)
    if not server_config.is_file():
        raise DockerSimulatorPlanError(f"{label} is not a file: {server_config}")
    return server_config


def build_docker_simulator_plan(
    scenario: str | Path = DEFAULT_SCENARIO,
    *,
    repository_root: str | Path | None = None,
    job_dir: str | Path | None = None,
    container_name: str = "multidetect-sim",
    control_port: int = 14540,
    telemetry_port: int = 14541,
    image: str | None = None,
    dry_run: bool = True,
    gpu_render: bool | None = None,
    gpu_device: str | int | None = None,
    gpu_devices: tuple[str, ...] | None = None,
    worker_index: int = 0,
    sim_network: str | None = None,
    sim_instance: int = 0,
    airframe_profile_id: str | None = None,
    px4_logger_mode: str | None = None,
    world_sdf_path: str | Path | None = None,
    px4_profile: str | None = None,
) -> DockerSimulatorPlan:
    """Resolve assets and render an isolated Docker command without running it."""

    profile = resolve_px4_profile(px4_profile)
    try:
        cpu_isolation = resolve_cpu_isolation(worker_index)
    except ValueError as exc:
        raise DockerSimulatorPlanError(str(exc)) from exc
    gpu_render, selected_gpu, resolved_gpu_devices = _resolve_gpu_selection(
        gpu_render=gpu_render,
        gpu_device=gpu_device,
        gpu_devices=gpu_devices,
        worker_index=worker_index,
    )
    image = resolve_runtime_image(image, gpu_render=gpu_render)
    if not _is_pinned_image(image) and not (gpu_render and _is_local_gpu_image(image)):
        raise DockerSimulatorPlanError(
            "image must be pinned by a 64-hex sha256 digest, or a local GPU variant "
            "multidetect/px4-sitl-gazebo:<tag>"
        )
    if not isinstance(container_name, str) or _SAFE_NAME.fullmatch(container_name) is None:
        raise DockerSimulatorPlanError("container_name contains unsupported characters")
    control_port = _port(control_port, label="control_port")
    telemetry_port = _port(telemetry_port, label="telemetry_port")
    if control_port == telemetry_port:
        raise DockerSimulatorPlanError("control and telemetry ports must differ")
    root = _path(repository_root or ROOT, label="repository_root")
    selected_network_mode = sim_network_mode(sim_network)
    if isinstance(sim_instance, bool) or not isinstance(sim_instance, int) or sim_instance < 0:
        raise DockerSimulatorPlanError("sim_instance must be a non-negative integer")
    container_network = "host" if selected_network_mode == "host" else sim_docker_network()
    output_job = _path(
        job_dir or root / "artifacts" / "evaluation" / f"docker-{container_name}",
        label="job_dir",
    )
    output_job.mkdir(parents=True, exist_ok=True)
    ports = SimulatorStackPorts(
        px4_control_port=control_port,
        px4_telemetry_port=telemetry_port,
    )
    try:
        # Suite-generated manifests live under --out, which can be outside a
        # pinned worktree. The runtime loader contains channel paths and checks
        # their hashes; build_stack_plan still binds all assets to `root`.
        source = scenario
        if not Path(scenario).expanduser().resolve().is_relative_to(root):
            source = load_runtime_scenario(scenario, mode=RuntimeMode.SIM)
        stack = build_stack_plan(
            source,
            repository_root=root,
            ports=ports,
            tool_capabilities={"px4": False, "gazebo": False},
            world_sdf_path=world_sdf_path,
        )
    except (SimulatorStackError, OSError, TypeError, ValueError) as exc:
        raise DockerSimulatorPlanError(f"invalid SIM stack: {exc}") from exc
    model_root = stack.assets.model_path.parent.parent.resolve()
    configured_resolved = os.environ.get("MULTIDETECT_SIM_FUEL_RESOLVED_ROOT", "").strip()
    if configured_resolved:
        candidate = Path(configured_resolved).expanduser()
        resolved_root = _path(
            candidate if candidate.is_absolute() else root / candidate,
            label="MULTIDETECT_SIM_FUEL_RESOLVED_ROOT",
        )
        if not resolved_root.is_dir():
            raise DockerSimulatorPlanError(
                f"MULTIDETECT_SIM_FUEL_RESOLVED_ROOT is not a directory: {resolved_root}"
            )
    else:
        resolved_root = (root / "artifacts" / "cache" / "gz-fuel" / "resolved").resolve()
    has_resolved_root = resolved_root.is_dir()
    world_path = stack.world_path.resolve()
    rtf_model_root = _resolve_rtf_model_root(root, world_path)
    rtf_model_root_sha256 = (
        _directory_assets_sha256(rtf_model_root) if rtf_model_root is not None else ""
    )
    rtf_server_config = _resolve_rtf_server_config(root, world_path)
    rtf_server_config_sha256 = (
        hashlib.sha256(rtf_server_config.read_bytes()).hexdigest()
        if rtf_server_config is not None else ""
    )
    repository_world_root = (root / "simulation" / "gazebo" / "worlds").resolve()
    external_world_resource_root = (
        world_path.parent
        if world_sdf_path is not None and world_path.parent != repository_world_root
        else None
    )
    if external_world_resource_root is not None and not external_world_resource_root.is_dir():
        raise DockerSimulatorPlanError(
            f"external world resource directory is missing: {external_world_resource_root}"
        )
    if os.environ.get("MD_GIMBAL_INVOCATION") is not None:
        from scripts.gimbal_gz_resources import FUEL, preflight

        configured = os.environ.get("MD_GIMBAL_FUEL_ROOT", "")
        if configured != str(FUEL) or not FUEL.is_dir() or FUEL.is_symlink():
            raise DockerSimulatorPlanError("candidate fuel root missing or mismatched")
        try:
            preflight(world_path, FUEL)
        except (OSError, ValueError, ET.ParseError) as exc:
            raise DockerSimulatorPlanError(f"candidate Gazebo resources invalid: {exc}") from exc
        resolved_root = FUEL
        has_resolved_root = True
    scripts_root = (root / "scripts").resolve()
    dem_path = stack.dem_path.resolve()
    if not (scripts_root / "gazebo_sensor_stream.py").is_file():
        raise DockerSimulatorPlanError(
            "repository scripts mount is missing gazebo_sensor_stream.py"
        )
    # ``stack`` already validated the vehicle/profile pair and supplied the
    # exact environment used by the native planner.  Convert host paths to
    # container paths while preserving scenario/seed identity and the same
    # PX4/Gazebo model selection.
    stack_environment = stack.environment_mapping
    vehicle_is_x500_gimbal = stack.vehicle_model.lower() in {
        "x500_gimbal",
        "px4_x500_gimbal",
    }
    selected_airframe_profile = airframe_profile_id or stack.airframe_profile_id
    gimbal_profile = vehicle_is_x500_gimbal or selected_airframe_profile.lower() in {
        "x500_gimbal",
        "px4_x500_gimbal",
    }
    model_name = "x500_gimbal" if vehicle_is_x500_gimbal else stack.model_name
    custom_airframe = None
    base_airframe = None
    custom_airframe_sha256 = ""
    staged_model_sdf = None
    staged_model_sha256 = ""
    extra_mounts: tuple[str, ...] = ()
    x1_wind_airspeed = None
    x1_wind_airspeed_sha256 = ""
    plugin_path = os.environ.get(X1_WIND_AIRSPEED_ENV)
    if plugin_path:
        if model_name != "delta_tailsitter_gimbal_cam" or rtf_server_config is None:
            raise DockerSimulatorPlanError(f"{X1_WIND_AIRSPEED_ENV} requires an X1 wind server config")
        plugins = ET.parse(rtf_server_config).findall("plugins/plugin")
        if (sum(p.get("filename") == "libx1_wind_airspeed.so"
                and p.get("name") == "multidetect::x1::WindAirspeed" for p in plugins) != 1
                or any(p.get("filename") == "gz-sim-air-speed-system"
                       or p.get("name") == "gz::sim::systems::AirSpeed" for p in plugins)
                or not any(p.get("name") == "gz::sim::systems::WindEffects" for p in plugins)):
            raise DockerSimulatorPlanError(f"{X1_WIND_AIRSPEED_ENV} requires a single replacement AirSpeed and WindEffects")
        x1_wind_airspeed = _path(plugin_path, label=X1_WIND_AIRSPEED_ENV)
        if not x1_wind_airspeed.is_file():
            raise DockerSimulatorPlanError(f"{X1_WIND_AIRSPEED_ENV} is not a file: {x1_wind_airspeed}")
        with x1_wind_airspeed.open("rb") as plugin_file:
            x1_wind_airspeed_sha256 = hashlib.file_digest(plugin_file, "sha256").hexdigest()
        extra_mounts += ("--mount", _mount(x1_wind_airspeed, CONTAINER_X1_WIND_AIRSPEED))
    if model_name in {"delta_tailsitter_mono_cam", "delta_tailsitter_gimbal_cam"}:
        # 沿用原来的 rcS -> SYS_AUTOSTART 路径，只挂入一份自定义脚本。
        airframe_root = root / "simulation/px4" / px4_airframe_set(profile)
        custom_airframe = airframe_root / (
            "4051_gz_delta_tailsitter_gimbal"
            if model_name == "delta_tailsitter_gimbal_cam"
            else "4050_gz_delta_tailsitter"
        )
        extra_mounts += (
            "--mount",
            _mount(custom_airframe,
                   f"/opt/px4-gazebo/etc/init.d-posix/airframes/{custom_airframe.name}"),
        )
        if model_name == "delta_tailsitter_gimbal_cam":
            # 4051 在 rcS 里 source 4050 的飞行参数，基础脚本也要一并挂入。
            base_airframe = airframe_root / "4050_gz_delta_tailsitter"
            extra_mounts += (
                "--mount",
                _mount(base_airframe,
                       f"/opt/px4-gazebo/etc/init.d-posix/airframes/{base_airframe.name}"),
            )
        custom_airframe_sha256 = hashlib.sha256(custom_airframe.read_bytes()).hexdigest()
        selected = select_visual_mesh(model_root / "delta_tailsitter")
        if selected is not None:
            # SDF 没有条件几何：将 CAD 外观版写入本次作业，再只读覆盖基础 SDF。
            # 它仍从同一 GZ_SIM_RESOURCE_PATH 读取网格，不改仓库和碰撞/动力学。
            staged_model_sdf = output_job / "delta_tailsitter.model.sdf"
            staged_model_sdf.write_text(selected[0], encoding="utf-8")
            staged_model_sha256 = hashlib.sha256(staged_model_sdf.read_bytes()).hexdigest()
            extra_mounts += (
                "--mount",
                _mount(staged_model_sdf, f"{CONTAINER_MODEL_ROOT}/delta_tailsitter/model.sdf"),
            )
    container_environment = {
        "HEADLESS": "1" if stack.headless else "0",
        "PX4_SYS_AUTOSTART": stack_environment.get(
            "PX4_SYS_AUTOSTART",
            (
                "4004"
                if stack.vehicle_class == "vtol"
                else "4001"
                if stack.vehicle_class == "multirotor"
                else "4003"
            ),
        ),
        "PX4_SIM_MODEL": stack_environment.get("PX4_SIM_MODEL", f"gz_{model_name}"),
        "PX4_GZ_WORLD": "default",
        "PX4_GZ_MODELS": CONTAINER_MODEL_ROOT,
        "PX4_GZ_WORLDS": CONTAINER_WORLD_ROOT,
        "GZ_SIM_RESOURCE_PATH": ":".join(
            value
            for value in (
                CONTAINER_RTF_MODEL_ROOT if rtf_model_root is not None else "",
                CONTAINER_EXTERNAL_WORLD_ROOT if external_world_resource_root else "",
                "/opt/multidetect-gz-fuel-resolved" if has_resolved_root else "",
                CONTAINER_MODEL_ROOT,
                CONTAINER_WORLD_ROOT,
                CONTAINER_IMAGE_MODEL_ROOT,
                CONTAINER_IMAGE_WORLD_ROOT,
            )
            if value
        ),
        "PX4_SIM_HOST": "host.docker.internal",
        "PX4_MAVLINK_UDP_PORT": str(control_port),
        "PX4_MAVLINK_TELEMETRY_PORT": str(telemetry_port),
        "MD_SIM_SCENARIO_ID": stack.scenario_id,
        "MD_SIM_SCENARIO_SHA256": stack.scenario_manifest_hash,
        "MD_SIM_SEED": str(stack.seed),
        "GZ_VERBOSE": "0",
        **{f"PX4_PARAM_{name}": value for name, value in sim_sensor_parameters(profile)},
    }
    if rtf_server_config is not None:
        container_environment["GZ_SIM_SERVER_CONFIG_PATH"] = CONTAINER_RTF_SERVER_CONFIG
    logger_mode = resolve_px4_logger_mode(px4_logger_mode)
    container_environment[PX4_LOGGER_MODE_ENV] = logger_mode
    daemon_mode = resolve_px4_daemon_mode()
    container_environment[PX4_DAEMON_MODE_ENV] = "1" if daemon_mode else "0"
    if logger_mode == "off":
        container_environment["SDLOG_BACKEND"] = "0"
        container_environment["PX4_PARAM_SDLOG_BACKEND"] = "0"
    if gimbal_profile:
        container_environment["PX4_SYS_AUTOSTART"] = "4019"
        container_environment["PX4_SIM_MODEL"] = "gz_x500_gimbal"
        container_environment["PX4_GZ_MODELS"] = CONTAINER_IMAGE_MODEL_ROOT
    if profile == "main":
        container_environment[PX4_PROFILE_ENV] = "main"
    # The gimbal overlay shadows the image-provided x500_gimbal model.  Keep
    # PX4 pointed at that image model root so its model://gimbal dependency is
    # resolved from the same upstream directory.
    container_model_root = (
        CONTAINER_IMAGE_MODEL_ROOT
        if gimbal_profile
        else CONTAINER_MODEL_ROOT
    )
    if gpu_render:
        # NVIDIA Container Toolkit injects the driver libraries.  EGL_PLATFORM
        # and the vendor manifest make the selection deterministic in a
        # display-less container; the stock PX4 rc script turns HEADLESS=1 into
        # gz sim --headless-rendering.
        container_environment.update(
            {
                "NVIDIA_DRIVER_CAPABILITIES": "graphics,utility,compute",
                "NVIDIA_VISIBLE_DEVICES": str(selected_gpu),
                "EGL_PLATFORM": "surfaceless",
                "GZ_SIM_RENDER_ENGINE": os.environ.get("GZ_SIM_RENDER_ENGINE", "ogre2"),
                "GZ_SIM_HEADLESS_RENDERING": os.environ.get("GZ_SIM_HEADLESS_RENDERING", "1"),
                "__EGL_VENDOR_LIBRARY_FILENAMES": NVIDIA_EGL_VENDOR_FILE,
                "LIBGL_ALWAYS_SOFTWARE": "0",
            }
        )
    for key in (
        "PX4_HOME_LAT",
        "PX4_HOME_LON",
        "PX4_HOME_ALT",
        "PX4_GZ_MODEL_POSE",
    ):
        if key in stack_environment:
            container_environment[key] = stack_environment[key]
    if selected_network_mode == "host":
        container_environment["PX4_SIM_HOST"] = "127.0.0.1"
        container_environment["GZ_PARTITION"] = container_name
        container_environment["MD_SIM_INSTANCE"] = str(sim_instance)
    environment_tokens = tuple(sorted(container_environment.items()))
    # The stock image starts Gazebo from rcS/px4-rc.gzsim.  Patch only the
    # disposable container copy: set the explicit host-facing control port,
    # make every stream use that same port, and retain the telemetry output
    # port.  No repository or image layer is modified.
    # Keep the sed programs in single quotes.  The stock rc file contains
    # literal shell variables (``$udp_gcs_port_local`` and
    # ``$mavlink_network_interface_arg``); putting those in a double-quoted
    # sed expression lets the wrapper shell expand them before sed sees the
    # regular expression, silently leaving the startup line unpatched.  A
    # single-quoted expression preserves the dollars and lets PX4 expand them
    # later when it sources the disposable rc copy.
    patch_assignment = (
        "sed -i -E 's|^[[:space:]]*udp_gcs_port_local=.*$|"
        f'udp_gcs_port_local={control_port}|\' "$RC"; '
    )
    mavlink_target = "127.0.0.1" if selected_network_mode == "host" else "$DOCKER_HOST_IP"
    patch_command = (
        "sed -i -E 's|^([[:space:]]*)mavlink start -x -u "
        "[$]udp_gcs_port_local.*$|"
        f"\\1mavlink start -x -t {mavlink_target} -u $udp_gcs_port_local "
        f'-o {telemetry_port} -r 4000000 -f $mavlink_network_interface_arg|\' "$RC"; '
    )
    logger_patch = ""
    if logger_mode == "poll":
        logger_rc = "/opt/px4-gazebo/etc/init.d/rc.logging"
        logger_patch = (
            f"LRC={logger_rc}; "
            # PX4 logger's -p argument is the numeric poll interval (ms),
            # while -t selects the timer/semaphore path that has been
            # observed to segfault in this pinned image.  Do not pass a
            # uORB topic name here: the logger CLI parses -p as an integer.
            "sed -i 's|logger start -b ${LOGGER_BUF} -t ${LOGGER_ARGS}|"
            "logger start -b ${LOGGER_BUF} -p 100 ${LOGGER_ARGS}|' \"$LRC\"; "
            "grep -Fq -- '-p 100' \"$LRC\" || exit 74; "
        )
    gpu_gz_wrapper = ""
    if gpu_render:
        # PX4's image starts Gazebo from its rc script.  Keep that startup path,
        # but make the two rendering flags explicit even if a future image
        # changes how HEADLESS is translated into gz arguments.
        gpu_gz_wrapper = (
            "MD_REAL_GZ=$(command -v gz); export MD_REAL_GZ; "
            "mkdir -p /tmp/multidetect-gz-bin; "
            "cat > /tmp/multidetect-gz-bin/gz <<'EOF'\n"
            "#!/bin/sh\n"
            "set -eu\n"
            "if [ \"${1:-}\" = sim ]; then\n"
            "  has_headless=0; has_engine=0; render_engine=${GZ_SIM_RENDER_ENGINE:-ogre2}\n"
            "  for arg in \"$@\"; do\n"
            "    [ \"$arg\" = --headless-rendering ] && has_headless=1\n"
            "    [ \"$arg\" = --render-engine ] && has_engine=1\n"
            "  done\n"
            "  if [ \"${GZ_SIM_HEADLESS_RENDERING:-1}\" = 1 ]; then\n"
            "    [ \"$has_headless\" -eq 1 ] || set -- \"$@\" --headless-rendering\n"
            "  fi\n"
            "  [ \"$has_engine\" -eq 1 ] || set -- \"$@\" --render-engine \"$render_engine\"\n"
            "fi\n"
            "exec \"$MD_REAL_GZ\" \"$@\"\n"
            "EOF\n"
            "chmod 0755 /tmp/multidetect-gz-bin/gz; "
            "export PATH=/tmp/multidetect-gz-bin:$PATH; "
        )
    # Docker Desktop routes host.docker.internal to the host loopback.  On Linux,
    # send to the exact address the host listens on (the selected network's
    # gateway); the PX4 image has no `ip` to discover it from inside.
    if selected_network_mode == "host":
        docker_host_ip = 'DOCKER_HOST_IP="127.0.0.1"; '
    elif os.name == "nt":
        docker_host_ip = (
            'DOCKER_HOST_IP="$(getent ahostsv4 host.docker.internal | '
            "awk '/STREAM/ {print $1; exit}')\"; "
        )
    elif sim_network is None:
        docker_host_ip = f'DOCKER_HOST_IP="{sim_listen_host(container_network)}"; '
    else:
        docker_host_ip = (
            f'DOCKER_HOST_IP="{sim_listen_host(container_network, mode=selected_network_mode)}"; '
        )
    px4_exec = (
        f"/opt/px4-gazebo/bin/px4 -i {sim_instance if selected_network_mode == 'host' else 0} -s etc/init.d-posix/rcS"
        + (" -d" if daemon_mode else "")
    )
    if profile == "main":
        readback = "; ".join(
            f"actual=; for _i in $(seq 1 90); do actual=$(/opt/px4-gazebo/bin/px4-param show -q {name} 2>/dev/null); "
            f"awk -v a=\"$actual\" -v e=\"{value}\" 'BEGIN{{exit !(a != \"\" && a+0 == e+0)}}' && break; sleep 1; done; "
            f"awk -v a=\"$actual\" -v e=\"{value}\" 'BEGIN{{exit !(a != \"\" && a+0 == e+0)}}' || {{ echo 'PX4 main parameter read-back mismatch: {name} expected {value} got' \"$actual\" >&2; kill \"$PX4_PID\"; exit 75; }}"
            for name, value in sim_sensor_parameters(profile)
        )
        px4_launch = f"{px4_exec} & PX4_PID=$!; sleep 2; {readback}; wait \"$PX4_PID\""
    else:
        px4_launch = f"exec {px4_exec}"
    startup = "".join(
        (
            "set -eu; ",
            docker_host_ip,
            'export DOCKER_HOST_IP; test -n "$DOCKER_HOST_IP"; ',
            "RC=/opt/px4-gazebo/etc/init.d-posix/px4-rc.mavlink; ",
            patch_assignment,
            patch_command,
            logger_patch,
            (
                "export PX4_NET_INTERFACE=lo; "
                if selected_network_mode == "host"
                else "export PX4_NET_INTERFACE=; "
            ),
            f"export PX4_GZ_MODELS={container_model_root}; ",
            "export PX4_GZ_WORLDS=/opt/px4-gazebo/share/gz/worlds; ",
            (
                "sed '/gz-sim-magnetometer-system/d' "
                f"{CONTAINER_RTF_SERVER_CONFIG} > {CONTAINER_SERVER_CONFIG}; "
                f"grep -q gz-sim-sensors-system {CONTAINER_SERVER_CONFIG} || exit 71; "
                f"if grep -q gz-sim-magnetometer-system {CONTAINER_SERVER_CONFIG}; then exit 70; fi; "
                f"export GZ_SIM_SERVER_CONFIG_PATH={CONTAINER_SERVER_CONFIG}; "
                + _ENABLE_WIND_EFFECTS
                + _WAIT_LONGER_FOR_GAZEBO
                if rtf_server_config is not None
                else SIM_STARTUP_PATCHES
            ),
            (f'export GZ_SIM_SYSTEM_PLUGIN_PATH="{CONTAINER_X1_PLUGIN_ROOT}'
             '${GZ_SIM_SYSTEM_PLUGIN_PATH:+:$GZ_SIM_SYSTEM_PLUGIN_PATH}"; '
             if x1_wind_airspeed is not None else ""),
            "export GZ_SIM_RESOURCE_PATH=",
            (f"{CONTAINER_RTF_MODEL_ROOT}:" if rtf_model_root is not None else ""),
            (f"{CONTAINER_EXTERNAL_WORLD_ROOT}:" if external_world_resource_root else ""),
            ("/opt/multidetect-gz-fuel-resolved:" if has_resolved_root else ""),
            "/opt/multidetect-gazebo-models:/opt/px4-gazebo/share/gz/worlds:",
            "/opt/px4-gazebo/share/gz/models:/opt/px4-gazebo/share/gz/worlds; ",
            gpu_gz_wrapper,
            px4_launch,
        )
    )
    network_tokens = (
        ("--network", "host")
        if selected_network_mode == "host"
        else (
            "--add-host",
            "host.docker.internal:host-gateway",
            "--network",
            container_network,
            "--publish",
            f"127.0.0.1:{control_port}:{control_port}/udp",
        )
    )
    command = (
        "docker",
        "run",
        "-d",
        "--name",
        container_name,
        "--label",
        "multidetect.purpose=simulator-docker",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges:true",
        *(cpu_isolation.docker_options if cpu_isolation else ()),
        *(
            ("--cgroup-parent", os.environ["MULTIDETECT_SIM_CGROUP_PARENT"].strip())
            if os.environ.get("MULTIDETECT_SIM_CGROUP_PARENT", "").strip() else ()
        ),
        *(('--gpus', f'device={selected_gpu}') if gpu_render else ()),
        *network_tokens,
        "--mount",
        _mount(model_root, CONTAINER_MODEL_ROOT),
        *(("--mount", _mount(rtf_server_config, CONTAINER_RTF_SERVER_CONFIG))
          if rtf_server_config is not None else ()),
        *(("--mount", _mount(rtf_model_root, CONTAINER_RTF_MODEL_ROOT))
          if rtf_model_root is not None else ()),
        *extra_mounts,
        *(
            ("--mount", _mount(resolved_root, "/opt/multidetect-gz-fuel-resolved"))
            if has_resolved_root
            else ()
        ),
        *(
            ("--mount", _mount(external_world_resource_root, CONTAINER_EXTERNAL_WORLD_ROOT))
            if external_world_resource_root is not None
            else ()
        ),
        "--mount",
        _mount(world_path, CONTAINER_WORLD),
        "--mount",
        _mount(scripts_root, CONTAINER_SCRIPT_ROOT),
        "--workdir",
        "/opt/px4-gazebo",
        "--entrypoint",
        "/bin/sh",
        *(token for key, value in environment_tokens for token in ("--env", f"{key}={value}")),
        image,
        "-c",
        startup,
    )
    cleanup = (
        ("docker", "stop", "--timeout", "2", container_name),
        ("docker", "rm", container_name),
    )
    return DockerSimulatorPlan(
        scenario_id=stack.scenario_id,
        scenario_manifest_hash=stack.scenario_manifest_hash,
        stack_plan_sha256=stack.evidence_hash,
        image=image,
        container_name=container_name,
        repository_root=root,
        model_root=model_root,
        world_path=world_path,
        scripts_root=scripts_root,
        dem_path=dem_path,
        terrain_dem_sha256=stack.assets.dem.sha256,
        host_control_port=control_port,
        host_telemetry_port=telemetry_port,
        command=command,
        cleanup_commands=cleanup,
        docker_executable=_docker_binary(),
        dry_run=dry_run,
        container_network_mode=container_network,
        vehicle_model=stack.vehicle_model,
        model_name=model_name,
        airframe_profile_id=selected_airframe_profile,
        environment=environment_tokens,
        assets=stack.assets,
        world_sdf_sha256=stack.assets.world.sha256,
        vehicle_model_sha256=stack.assets.model.sha256,
        vehicle_config_sha256=stack.assets.model_config.sha256,
        stack_assets_sha256=stack.assets.aggregate_sha256,
        model_root_assets_sha256=stack.assets.model_root.aggregate_sha256,
        fuel_resolved_root=resolved_root if has_resolved_root else None,
        rtf_model_root=rtf_model_root,
        rtf_model_root_sha256=rtf_model_root_sha256,
        rtf_server_config=rtf_server_config,
        rtf_server_config_sha256=rtf_server_config_sha256,
        x1_wind_airspeed=x1_wind_airspeed,
        x1_wind_airspeed_sha256=x1_wind_airspeed_sha256,
        external_world_sdf=world_sdf_path is not None,
        external_world_resource_root=external_world_resource_root,
        gpu_render=gpu_render,
        gpu_device=selected_gpu,
        gpu_devices=resolved_gpu_devices,
        worker_index=worker_index,
        cpu_isolation=cpu_isolation,
        custom_airframe_path=custom_airframe,
        custom_airframe_sha256=custom_airframe_sha256,
        base_airframe_path=base_airframe,
        base_airframe_sha256=(hashlib.sha256(base_airframe.read_bytes()).hexdigest() if base_airframe else ""),
        px4_profile=profile,
        staged_model_sdf=staged_model_sdf,
        staged_model_sha256=staged_model_sha256,
    )


build_simulator_docker_plan = build_docker_simulator_plan
plan_simulator_docker = build_docker_simulator_plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Plan an isolated Docker PX4/Gazebo SIM run"
    )
    parser.add_argument("--scenario", type=Path, default=DEFAULT_SCENARIO)
    parser.add_argument("--repository-root", "--repo-root", dest="repository_root", type=Path)
    parser.add_argument("--job-dir", type=Path)
    parser.add_argument("--container-name", default="multidetect-sim")
    parser.add_argument("--control-port", type=int, default=14540)
    parser.add_argument("--telemetry-port", type=int, default=14541)
    parser.add_argument("--image", default=None, help="explicit image; otherwise environment, then GPU/CPU default")
    parser.add_argument(
        "--gpu-render",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="enable NVIDIA EGL/Ogre2 headless rendering (also via MULTIDETECT_SIM_GPU)",
    )
    parser.add_argument("--gpu-device", type=str, default=None)
    parser.add_argument("--gpu-devices", type=str, default=None, help="comma-separated worker GPU pool")
    parser.add_argument("--worker-index", type=int, default=0)
    parser.add_argument("--sim-network", choices=("bridge", "host"), default=None)
    parser.add_argument("--sim-instance", type=int, default=0)
    parser.add_argument("--px4-profile", choices=("pinned", "main"), default=None)
    parser.add_argument("--out", type=Path)
    parser.add_argument(
        "--strict",
        action="store_true",
        help="require Docker to be discoverable",
    )
    args = parser.parse_args(argv)
    try:
        plan = build_docker_simulator_plan(
            args.scenario,
            repository_root=args.repository_root,
            job_dir=args.job_dir,
            container_name=args.container_name,
            control_port=args.control_port,
            telemetry_port=args.telemetry_port,
            image=args.image,
            dry_run=not args.strict,
            gpu_render=args.gpu_render,
            gpu_device=args.gpu_device,
            gpu_devices=_split_gpu_list(args.gpu_devices, label="--gpu-devices")
            if args.gpu_devices is not None
            else None,
            worker_index=args.worker_index,
            sim_network=args.sim_network,
            sim_instance=args.sim_instance,
            px4_profile=args.px4_profile,
        )
        if args.strict and plan.docker_executable is None:
            raise DockerSimulatorPlanError("Docker executable not found")
        if args.out is not None:
            plan.write_json(args.out)
        print(json.dumps(plan.to_mapping_with_hash(), ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    except (DockerSimulatorPlanError, OSError, TypeError, ValueError) as exc:
        print(f"simulator docker-plan: {exc}")
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


__all__ = [
    "PINNED_IMAGE",
    "DockerSimulatorPlanError",
    "SimulatorDockerPlanError",
    "DockerSimulatorPlan",
    "build_docker_simulator_plan",
    "build_simulator_docker_plan",
    "plan_simulator_docker",
    "main",
]
