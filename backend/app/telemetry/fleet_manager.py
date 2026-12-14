"""Fixed-command adapter for the allowlisted SITL fleet manager. How the command reaches the simulator host (WSL, this machine or SSH)
is decided only by app/sim_runner.py; this module builds and validates the arguments."""
from __future__ import annotations

import json
import subprocess
import threading
import time
from typing import Any
import uuid

from .. import config, sim_runner
from ._copy import copy_value
from ..mission_planning.start import validate_home


# Today's Windows values, kept for reference and compatibility; the commands themselves come from sim_runner (which uses these as its WSL defaults).
WSL_DISTRIBUTION = sim_runner.WSL_DEFAULT_DISTRO
WSL_MANAGER_PATH = f"{sim_runner.WSL_DEFAULT_TOOLS_DIR}/{sim_runner.FLEET_MANAGER_TOOL}"
PX4_ROOT = sim_runner.WSL_DEFAULT_PX4_ROOT
# How many aircraft this machine runs reliably (config.SIM_MAX_AIRCRAFT, set from measurements). It limits ACTIVATING and STARTING simulated aircraft only.
FLEET_CAPACITY = config.SIM_MAX_AIRCRAFT
_ACTIONS = {"status", "activate", "stop", "relocate", "start", "progress", "inventory", "clean"}
BATCH_RANGE = (1, 16)


def _home_arguments(home: dict[str, Any]) -> list[str]:
    """Three range-checked numbers rendered as fixed-format decimals; nothing else from `home` reaches argv."""
    latitude, longitude, altitude = validate_home(home.get("latitude"), home.get("longitude"), home.get("altitude_m"))
    # The `=` form keeps a negative number from being read as an option by the WSL-side argument parser.
    return [f"--home-lat={latitude:.7f}", f"--home-lon={longitude:.7f}", f"--home-alt={altitude:.2f}"]


def _spawn_arguments(home: dict[str, Any]) -> list[str]:
    """Each aircraft's spawn offset from the home as `--spawn-pose=INSTANCE:EAST:NORTH` (fixed-format numbers; the WSL manager range-checks them again)."""
    arguments = []
    seen: set[int] = set()
    for pose in home.get("spawn") or []:
        instance, east, north = pose.get("instance"), pose.get("east_m"), pose.get("north_m")
        if isinstance(instance, bool) or not isinstance(instance, int) or not 0 <= instance < FLEET_CAPACITY or instance in seen:
            raise ValueError("spawn instance must be a unique number within fleet capacity")
        if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not -1_500_000.0 <= value <= 1_500_000.0 for value in (east, north)):
            raise ValueError("spawn offsets must be numbers within 1,500 km")
        seen.add(instance)
        arguments.append(f"--spawn-pose={instance}:{float(east):.2f}:{float(north):.2f}")
    return arguments


def _profile_arguments(profile: dict[str, Any]) -> list[str]:
    """The long-range profile as fixed-format numbers; the WSL manager range-checks them again."""
    enabled = profile.get("enabled")
    if not isinstance(enabled, bool):
        raise ValueError("profile.enabled must be true or false")
    arguments = ["--long-range-profile", "on" if enabled else "off"]
    for key, option, low, high in (("speed_cap_mps", "--speed-cap", 1, 150), ("accel_mps2", "--accel-cap", 1, 30), ("tilt_deg", "--tilt-max", 20, 85),
                                   ("ground_extent_m", "--ground-extent", 1000, 20_000_000)):
        value = profile.get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            raise ValueError(f"profile.{key} must be a number from {low} to {high}")
        arguments.append(f"{option}={float(value):.1f}")
    return arguments


def build_fleet_manager_command(action: str, *, count: int | None = None,
                                instances: list[int] | None = None,
                                request_id: str | None = None,
                                ports: dict[str, int] | None = None,
                                home: dict[str, Any] | None = None,
                                profile: dict[str, Any] | None = None,
                                stop_first: bool = False,
                                batch: int | None = None) -> list[str]:
    if action not in _ACTIONS:
        raise ValueError("unsupported fleet operation")
    runner = sim_runner.get_runner()
    command = [action, "--px4-root", runner.px4_root]          # the tool's own arguments; wrapped for the simulator host on return
    if action in {"activate", "relocate", "start"}:
        if count is None or not 1 <= count <= FLEET_CAPACITY:
            raise ValueError(f"fleet count must be between 1 and {FLEET_CAPACITY}")
        if action == "relocate" and home is None:
            raise ValueError("relocate requires a simulation home")
        command.extend(("--count", str(count)))
    if action == "start":
        # Staged start: optionally only some instances (retry the missing ones), stop first (a restart), and the batch size.
        if instances:
            if len(set(instances)) != len(instances) or any(isinstance(item, bool) or not isinstance(item, int) or not 0 <= item < count for item in instances):
                raise ValueError("start instances must be unique numbers within the requested count")
            command.append("--instances")
            command.extend(str(item) for item in sorted(instances))
        if stop_first:
            command.append("--stop-first")
        if batch is not None:
            if isinstance(batch, bool) or not isinstance(batch, int) or not BATCH_RANGE[0] <= batch <= BATCH_RANGE[1]:
                raise ValueError(f"batch must be a whole number from {BATCH_RANGE[0]} to {BATCH_RANGE[1]}")
            command.extend(("--batch", str(batch)))
    elif stop_first or batch is not None:
        raise ValueError("stop_first and batch are only accepted by start")
    if action in {"activate", "relocate", "status", "start", "progress"}:   # status compares the running bridges with these same ports
        for key, option in (("telemetry_forward", "--telemetry-forward-port"),
                            ("telemetry_source", "--telemetry-source-port"),
                            ("pose_forward", "--pose-forward-port"), ("pose_source", "--pose-source-port")):
            value = (ports or {}).get(key)
            if value is not None:
                if not isinstance(value, int) or not 1024 <= value <= 65535:
                    raise ValueError("bridge ports must be integers from 1024 to 65535")
                command.extend((option, str(value)))
    if action in {"activate", "relocate", "start"}:
        command.extend(("--gazebo-gui", "on" if config.GAZEBO_GUI else "off", "--gazebo-config", "light" if config.GAZEBO_LIGHT_CONFIG else "stock"))
        if home is not None:
            command.extend(_home_arguments(home))
            command.extend(_spawn_arguments(home))
        if profile is not None:
            command.extend(_profile_arguments(profile))
    elif home is not None or profile is not None:
        raise ValueError("a simulation home or profile is only accepted by activate, relocate and start")
    elif action == "stop":
        values = instances or []
        if not values or len(values) != len(set(values)) or any(not 0 <= item < FLEET_CAPACITY for item in values):
            raise ValueError("stop requires unique managed instance IDs within fleet capacity")
        command.append("--instances")
        command.extend(str(item) for item in values)
    elif count is not None or instances:
        if action == "start":
            pass
        else:
            raise ValueError("unused fleet operation arguments are not accepted")
    if request_id is not None:
        try:
            uuid.UUID(request_id)
        except ValueError as exc:
            raise ValueError("request_id must be a UUID") from exc
        command.extend(("--request-id", request_id))
    return runner.tool_command(sim_runner.FLEET_MANAGER_TOOL, command)


# `status` starts a Python process inside WSL (about 0.5-3 s, more on a busy machine) and Mission Control's pre-start checks, fleet status and plan checks all ask for it
# several times a minute. A caller that can tolerate a few seconds of age passes `max_age_seconds`: concurrent callers then share ONE WSL call (single flight), and any
# action that changes the simulation clears the cache. The default (0) never caches.
STATUS_CACHE_SECONDS = 4.0
_STATUS_CACHE: dict[str, Any] = {"at": 0.0, "value": None}
_STATUS_LOCK = threading.Lock()


def clear_status_cache() -> None:
    with _STATUS_LOCK:
        _STATUS_CACHE.update(at=0.0, value=None)


def invoke_fleet_manager(action: str, *, count: int | None = None,
                         instances: list[int] | None = None,
                         request_id: str | None = None,
                         timeout_seconds: int = 35,
                         home: dict[str, Any] | None = None,
                         stop_first: bool = False,
                         batch: int | None = None,
                         max_age_seconds: float = 0.0) -> dict[str, Any]:
    if action == "status" and max_age_seconds > 0:
        with _STATUS_LOCK:
            if _STATUS_CACHE["value"] is not None and time.monotonic() - _STATUS_CACHE["at"] <= max_age_seconds:
                return copy_value(_STATUS_CACHE["value"])
            value = _invoke_fleet_manager(action, count=count, instances=instances, request_id=request_id, timeout_seconds=timeout_seconds, home=home, stop_first=stop_first, batch=batch)
            if not value.get("failure"):
                _STATUS_CACHE.update(at=time.monotonic(), value=copy_value(value))
            return value
    if action in {"activate", "relocate", "start", "stop", "clean"}:
        clear_status_cache()
    return _invoke_fleet_manager(action, count=count, instances=instances, request_id=request_id, timeout_seconds=timeout_seconds, home=home, stop_first=stop_first, batch=batch)


def _invoke_fleet_manager(action: str, *, count: int | None = None,
                          instances: list[int] | None = None,
                          request_id: str | None = None,
                          timeout_seconds: int = 35,
                          home: dict[str, Any] | None = None,
                          stop_first: bool = False,
                          batch: int | None = None) -> dict[str, Any]:
    ports = None
    profile = None
    if action in {"activate", "relocate", "status", "start", "progress"}:
        from ..config import (GAZEBO_POSE_UDP_ALLOWED_SOURCE_PORT, GAZEBO_POSE_UDP_BIND_PORT, PX4_UDP_ALLOWED_SOURCE_PORT, PX4_UDP_BIND_PORT)
        ports = {"telemetry_forward": PX4_UDP_BIND_PORT, "telemetry_source": PX4_UDP_ALLOWED_SOURCE_PORT,
                 "pose_forward": GAZEBO_POSE_UDP_BIND_PORT, "pose_source": GAZEBO_POSE_UDP_ALLOWED_SOURCE_PORT}
    if action in {"activate", "relocate", "start"}:
        from ..config import LONG_RANGE_ACCEL_MPS2, LONG_RANGE_GROUND_EXTENT_M, LONG_RANGE_PROFILE_ENABLED, LONG_RANGE_TILT_DEG, MP_MAX_SPEED_MPS
        profile = {"enabled": LONG_RANGE_PROFILE_ENABLED, "speed_cap_mps": MP_MAX_SPEED_MPS,
                   "accel_mps2": LONG_RANGE_ACCEL_MPS2, "tilt_deg": LONG_RANGE_TILT_DEG, "ground_extent_m": LONG_RANGE_GROUND_EXTENT_M}
    try:
        command = build_fleet_manager_command(action, count=count, instances=instances,
                                              request_id=request_id, ports=ports, home=home, profile=profile,
                                              stop_first=stop_first, batch=batch)
    except sim_runner.SimRunnerConfigError as exc:
        return {"failure": f"Simulator backend is not configured: {exc}", "manager": "px4_wsl_fleet_v1"}
    try:
        result = sim_runner.get_runner().run(command, timeout=timeout_seconds, runner=subprocess.run)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"failure": f"WSL fleet manager could not complete: {type(exc).__name__}",
                "manager": "px4_wsl_fleet_v1"}
    try:
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        if not isinstance(payload, dict):
            raise ValueError
    except (IndexError, json.JSONDecodeError, ValueError):
        return {"failure": "WSL fleet manager returned an invalid status response",
                "manager": "px4_wsl_fleet_v1", "exit_code": result.returncode}
    if result.returncode and not payload.get("failure"):
        payload["failure"] = "WSL fleet manager reported a non-zero exit status"
    return payload
