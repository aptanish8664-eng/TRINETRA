"""Fixed-command adapter for the allowlisted SITL mission executor (reached through app/sim_runner.py: WSL, this machine or SSH).

Like the fleet manager adapter: the backend can only run one script with a fixed action and validated arguments.
A mission is passed on standard input as JSON built from numbers (see app/mission_execution/items.py); the
executor validates it again. Nothing from a browser reaches a shell or a MAVLink socket.
"""
from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from typing import Any

from .. import sim_runner
from .fleet_manager import FLEET_CAPACITY, PX4_ROOT, WSL_DISTRIBUTION  # noqa: F401  (kept for compatibility)

WSL_EXECUTOR_PATH = f"{sim_runner.WSL_DEFAULT_TOOLS_DIR}/{sim_runner.MISSION_EXECUTOR_TOOL}"   # today's Windows value, for reference
_ACTIONS = {"start", "status", "status-batch", "pause", "resume", "abort", "land", "disarm", "cleanup", "end"}
_EXECUTION_ID = re.compile(r"^[0-9a-f]{32}$")


def build_executor_command(action: str, *, instance: int = 0, execution_id: str | None = None,
                           events_after: int | None = None) -> list[str]:
    if action not in _ACTIONS:
        raise ValueError("unsupported executor operation")
    if isinstance(instance, bool) or not isinstance(instance, int) or not 0 <= instance < FLEET_CAPACITY:
        raise ValueError("instance must be within the fleet capacity")
    runner = sim_runner.get_runner()
    command = [action, "--instance", str(instance), "--px4-root", runner.px4_root]   # wrapped for the simulator host on return
    if action == "status-batch":
        raise ValueError("status-batch is built by build_batch_command")
    if action in {"pause", "resume", "abort"} or (action == "land" and execution_id is not None):
        if execution_id is None or not _EXECUTION_ID.fullmatch(execution_id):
            raise ValueError("a control command needs the execution id (32 lowercase hex characters)")
        command.extend(("--execution-id", execution_id))
    elif execution_id is not None:
        raise ValueError("the execution id is only accepted by control commands")
    if action == "status":
        if events_after is not None:
            if isinstance(events_after, bool) or not isinstance(events_after, int) or not -1 <= events_after <= 10_000_000:
                raise ValueError("events_after must be an integer")
            command.extend(("--events-after", str(events_after)))
    elif events_after is not None:
        raise ValueError("events_after is only accepted by status")
    return runner.tool_command(sim_runner.MISSION_EXECUTOR_TOOL, command)


def build_batch_command(pairs: list[tuple[int, int]]) -> list[str]:
    """One read-only status call for several instances: `instance:events_after` pairs, every number validated."""
    if not 1 <= len(pairs) <= FLEET_CAPACITY:
        raise ValueError("a status batch needs between 1 and the fleet capacity instances")
    for instance, after in pairs:
        if isinstance(instance, bool) or not isinstance(instance, int) or not 0 <= instance < FLEET_CAPACITY:
            raise ValueError("instance must be within the fleet capacity")
        if isinstance(after, bool) or not isinstance(after, int) or not -1 <= after <= 10_000_000:
            raise ValueError("events_after must be an integer")
    runner = sim_runner.get_runner()
    return runner.tool_command(sim_runner.MISSION_EXECUTOR_TOOL, ["status-batch", "--batch",
                               ",".join(f"{instance}:{after}" for instance, after in pairs), "--px4-root", runner.px4_root])


# Status reads are shared. Every page, every poll and every run used to start its own wsl.exe (about 0.3-0.5 s each, several a second with a few aircraft flying), which
# is what kept the backend and the host busy. One call now answers for all recently asked instances and is reused for STATUS_SHARE_S.
STATUS_SHARE_S = 1.5          # an answer this young is used as it is
STATUS_STALE_OK_S = 5.0       # an answer up to this old is still returned at once while a fresh one is read in the background (no request waits for WSL)
_ASK_WINDOW_S = 30.0
_state_lock = threading.Lock()                                  # protects the two dictionaries below (never held while WSL is called)
_fetch_lock = threading.Lock()                                  # one WSL call at a time
_asked: dict[int, tuple[float, int]] = {}                       # instance -> (when last asked, events_after it needs)
_answers: dict[int, tuple[float, int, dict[str, Any]]] = {}     # instance -> (when read, events_after used, answer)
_refreshing = threading.Event()


def reset_status_share() -> None:
    with _state_lock:
        _asked.clear(); _answers.clear()
    _refreshing.clear()


def _refresh(timeout_seconds: int) -> None:
    """One WSL call for every recently asked instance; the answers replace the held ones."""
    with _fetch_lock:
        with _state_lock:
            pairs = sorted((key, after) for key, (_when, after) in _asked.items())
        if not pairs:
            return
        fetched = _run_batch(pairs, timeout_seconds)
        when = time.monotonic()
        with _state_lock:
            for key, after in pairs:
                _answers[key] = (when, after, fetched.get(key, {"failure": "WSL mission executor gave no answer for this instance", "failure_code": "executor_unreachable"}))


def _refresh_in_background(timeout_seconds: int) -> None:
    try:
        _refresh(timeout_seconds)
    finally:
        _refreshing.clear()


def _shared_status(instance: int, events_after: int | None, timeout_seconds: int) -> dict[str, Any]:
    need = -1 if events_after is None else events_after
    now = time.monotonic()
    with _state_lock:
        _asked[instance] = (now, need)
        for key in [key for key, (when, _after) in _asked.items() if now - when > _ASK_WINDOW_S]:
            _asked.pop(key, None); _answers.pop(key, None)
        held = _answers.get(instance)
    usable = held is not None and held[1] <= need and now - held[0] < STATUS_STALE_OK_S
    if not usable:                                              # nothing usable yet: this caller waits for the one shared call
        with _fetch_lock:
            with _state_lock:
                held = _answers.get(instance)
            if held is None or held[1] > need or time.monotonic() - held[0] >= STATUS_SHARE_S:
                pass
            else:
                usable = True
        if not usable:
            _refresh(timeout_seconds)
        with _state_lock:
            held = _answers[instance]
    elif now - held[0] >= STATUS_SHARE_S and not _refreshing.is_set():
        _refreshing.set()
        threading.Thread(target=_refresh_in_background, args=(timeout_seconds,), name="executor-status-refresh", daemon=True).start()
    answer = held[2]
    if "events" in answer and need >= 0:           # the shared answer may start earlier than this caller needs
        answer = {**answer, "events": [item for item in answer["events"] if not isinstance(item, dict) or not isinstance(item.get("index"), int) or item["index"] > need]}
    return answer


def _run_batch(pairs: list[tuple[int, int]], timeout_seconds: int) -> dict[int, dict[str, Any]]:
    def failed(text: str, code: str = "executor_unreachable") -> dict[int, dict[str, Any]]:
        return {instance: {"failure": text, "failure_code": code} for instance, _after in pairs}
    try:
        result = sim_runner.get_runner().run(build_batch_command(pairs), timeout=timeout_seconds, runner=subprocess.run)
    except sim_runner.SimRunnerConfigError as exc:
        return failed(f"Simulator backend is not configured: {exc}")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return failed(f"WSL mission executor could not complete: {type(exc).__name__}")
    try:
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        results = payload["results"]
        if not isinstance(results, dict):
            raise ValueError
    except (IndexError, KeyError, TypeError, json.JSONDecodeError, ValueError):
        return failed("WSL mission executor returned an invalid response")
    return {int(key): value for key, value in results.items() if isinstance(value, dict) and key.isdigit()}


def invoke_mission_executor(action: str, *, instance: int = 0, execution_id: str | None = None,
                            events_after: int | None = None, mission: dict[str, Any] | None = None,
                            timeout_seconds: int = 20) -> dict[str, Any]:
    if (action == "start") != (mission is not None):
        raise ValueError("a mission is required for start and only for start")
    try:
        command = build_executor_command(action, instance=instance, execution_id=execution_id, events_after=events_after)
    except sim_runner.SimRunnerConfigError as exc:
        return {"failure": f"Simulator backend is not configured: {exc}", "failure_code": "executor_unreachable"}
    if action == "status":                                   # read-only: shared with every other recent reader
        return _shared_status(instance, events_after, timeout_seconds)
    try:
        result = sim_runner.get_runner().run(command, timeout=timeout_seconds, runner=subprocess.run,
                                             input=json.dumps(mission, allow_nan=False) if mission is not None else None)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"failure": f"WSL mission executor could not complete: {type(exc).__name__}", "failure_code": "executor_unreachable"}
    try:
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        if not isinstance(payload, dict):
            raise ValueError
    except (IndexError, json.JSONDecodeError, ValueError):
        return {"failure": "WSL mission executor returned an invalid response", "failure_code": "executor_unreachable", "exit_code": result.returncode}
    if result.returncode and not payload.get("failure"):
        payload["failure"] = "WSL mission executor reported a non-zero exit status"
        payload.setdefault("failure_code", "executor_error")
    return payload
