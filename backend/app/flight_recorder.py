"""Flight recorder for mission replay. Software-only: it reads what TRINETRA already receives from PX4 SITL and stores it; it sends nothing.

While any mission run is active it:

* stores each flying aircraft's position once per second (`flight_track_samples`, written in batches every FLUSH_EVERY_S), from the PX4 telemetry
  the backend receives (GLOBAL_POSITION_INT). Only a valid, fresh position is stored; a gap in telemetry is a gap in the track, never filled in.
  Recordings are permanent: nothing here or elsewhere prunes or caps them;
* asks the live threat monitor for each deployment every OBSERVE_EVERY_S and records every Watch / Suspected / Confirmed level change in the run's
  story (operator_control._observe, the same code the Mission Control threat summary uses), so a flight that nobody watched still has its level
  history. Recording is not an action: no suggestion is ever executed.

TRINETRA_FLIGHT_RECORDER=off disables it (the tests do; they call FlightRecorder.tick()).
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from .persistence.database import active_mission_executions, add_flight_track_samples, get_mission_deployment

LOGGER = logging.getLogger("trinetra.flight_recorder")
SAMPLE_EVERY_S = 1.0
FLUSH_EVERY_S = 5.0
OBSERVE_EVERY_S = 2.0
MAX_TELEMETRY_AGE_S = 3.0          # an older position is not stored (the aircraft may have moved on since)
MAX_BUFFER = 200_000               # only while the database refuses writes: unwritten samples wait in memory (about 9 hours of 6 aircraft)
STOP_WAIT_S = 10.0                 # how long shutdown waits for the last batch to be written


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class FlightRecorder:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic, wall: Callable[[], datetime] = _utcnow_naive):
        self.clock, self.wall = clock, wall
        self.buffer: list[dict[str, Any]] = []
        self.last_sample: dict[str, float] = {}           # execution id -> clock of its last stored sample
        self.last_flush = clock()
        self.last_observe = -1e9
        self.dropped = 0
        self.stored = 0

    # ---------------------------------------------------------------- one pass
    def tick(self) -> None:
        from . import research_routes
        now = self.clock()
        active = active_mission_executions()
        store = research_routes.telemetry_store
        if active and store is not None:
            vehicles = {item.get("id"): item for item in store.snapshot(include_trails=False).get("vehicles", [])}
            for run in active:
                if now - self.last_sample.get(run["id"], -1e9) < SAMPLE_EVERY_S - 0.05:
                    continue
                sample = self._sample(run, vehicles.get(run["aircraft_id"]))
                if sample is not None:
                    self.buffer.append(sample)
                    self.last_sample[run["id"]] = now
            live_ids = {run["id"] for run in active}
            for key in [key for key in self.last_sample if key not in live_ids]:
                self.last_sample.pop(key, None)
        if self.buffer and (now - self.last_flush >= FLUSH_EVERY_S or not active):
            self.flush()
        if active and now - self.last_observe >= OBSERVE_EVERY_S:
            self.last_observe = now
            self.observe(active)

    def _sample(self, run: dict[str, Any], vehicle: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        if vehicle is None:
            return None
        position = vehicle.get("position") or {}
        age = vehicle.get("telemetry_age_seconds")
        if position.get("valid") is False or not isinstance(position.get("latitude"), (int, float)) or not isinstance(position.get("longitude"), (int, float)):
            return None
        if not isinstance(age, (int, float)) or age > MAX_TELEMETRY_AGE_S:
            return None
        relative = position.get("relative_altitude_m")
        return {"execution_id": run["id"], "deployment_id": run["deployment_id"], "aircraft_id": run["aircraft_id"], "sampled_at": self.wall(),
                "latitude": float(position["latitude"]), "longitude": float(position["longitude"]),
                "relative_altitude_m": float(relative) if isinstance(relative, (int, float)) else None, "armed": vehicle.get("armed")}

    def flush(self) -> None:
        self.last_flush = self.clock()
        batch, self.buffer = self.buffer, []
        try:
            self.stored += add_flight_track_samples(batch)
        except Exception:  # noqa: BLE001 - recording must never take the backend down; a loss is logged and counted
            LOGGER.exception("flight track batch of %d samples could not be stored; it is kept and tried again", len(batch))
            self.buffer = batch[-MAX_BUFFER:]
            lost = len(batch) - len(self.buffer)
            if lost:
                self.dropped += lost
                LOGGER.error("RECORDING LOST: %d flight track samples were discarded because the database has refused writes for too long (%d in total)", lost, self.dropped)

    def observe(self, active: list[dict[str, Any]]) -> None:
        """Record level changes for every deployment that is flying, with the roles of its own plan (and its run-time role changes)."""
        from . import operator_control, research_routes
        from .mission_planning.schemas import MissionPlan
        if research_routes.telemetry_store is None:
            return
        by_deployment: dict[str, set[str]] = {}
        for run in active:
            by_deployment.setdefault(run["deployment_id"], set()).add(run["aircraft_id"])
        for deployment_id, flying in by_deployment.items():
            try:
                deployment = get_mission_deployment(deployment_id) or {}
                intent = deployment.get("intent") or {}
                roles: dict[str, str] = {}
                aircraft = set(flying)
                if intent.get("schema_version") == 2 and intent.get("mission_plan"):
                    plan = MissionPlan.model_validate(intent["mission_plan"])
                    roles = {item.uav_id: item.role for item in plan.aircraft if item.role}
                    aircraft |= {item.uav_id for item in plan.aircraft}
                roles.update(research_routes.ROLE_OVERRIDES.get(deployment_id, {}))
                roles = {key: value for key, value in roles.items() if value in research_routes.engine.ROLE_WEIGHT}
                rows = [row for row in research_routes.live_for_roles(roles).get("aircraft", []) if row.get("assessment") and row.get("aircraft_id") in aircraft]
                operator_control._observe(deployment_id, rows, "server monitor")
            except Exception:  # noqa: BLE001
                LOGGER.exception("level observation for deployment %s failed", deployment_id)


_recorder: Optional[FlightRecorder] = None
_thread: Optional[threading.Thread] = None
_stop = threading.Event()


def enabled() -> bool:
    return os.environ.get("TRINETRA_FLIGHT_RECORDER", "on").strip().lower() not in ("off", "0", "false", "no")


def start() -> Optional[FlightRecorder]:
    """Starts the recorder thread (once). Returns None when it is disabled."""
    global _recorder, _thread
    if not enabled():
        return None
    if _recorder is not None:
        return _recorder
    recorder = FlightRecorder()
    _recorder = recorder
    _stop.clear()

    def loop() -> None:
        while not _stop.wait(0.5):
            try:
                recorder.tick()
            except Exception:  # noqa: BLE001
                LOGGER.exception("flight recorder tick failed")
        try:
            recorder.flush()
        except Exception:  # noqa: BLE001
            LOGGER.exception("final flight recorder flush failed")

    _thread = threading.Thread(target=loop, name="flight-recorder", daemon=True)
    _thread.start()
    return recorder


def stop() -> None:
    """Ends the recorder and waits for its last batch: a server shutdown must not lose the newest seconds of a flight."""
    global _recorder, _thread
    _stop.set()
    if _thread is not None:
        _thread.join(STOP_WAIT_S)
    _recorder = _thread = None
