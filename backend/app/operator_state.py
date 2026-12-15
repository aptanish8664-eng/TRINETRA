"""Keeps what the operator decided during a flight across a backend restart (SQLite or PostgreSQL, table `operator_state`).

The live copies stay in memory (fast, and what the endpoints read); every change is also written to the database, and `restore()` fills the memory again when the backend
starts. A database problem is logged and never stops a response: the page keeps working from memory and says nothing false, it just would not survive a restart.

Stored: role changes after a reassign or a switch of primary (`ROLE_OVERRIDES`), acknowledgements with their reminder threshold, the attack story, and the route a reassigned
or resumed aircraft is really flying. NOT stored: the probability sparkline (it refills within a minute) and the last level seen per aircraft.
"""
from __future__ import annotations

import logging
from typing import Any

from . import research_routes
from .persistence import database

LOGGER = logging.getLogger("trinetra.operator_state")


def _safe(action: str, call: Any, *args: Any, **kwargs: Any) -> None:
    try:
        call(*args, **kwargs)
    except Exception:  # noqa: BLE001 - a storage problem must never break a flight control
        LOGGER.exception("operator state %s could not be stored", action)


def set_roles(deployment_id: str, changes: dict[str, str]) -> None:
    """Role changes of this deployment (aircraft -> role): memory first, then the database."""
    current = research_routes.ROLE_OVERRIDES.setdefault(deployment_id, {})
    current.update(changes)
    _safe("roles", database.operator_state_put, deployment_id, "roles", "", dict(current), replace=True)


def save_ack(deployment_id: str, aircraft_id: str, entry: dict[str, Any]) -> None:
    _safe("acknowledgement", database.operator_state_put, deployment_id, "ack", aircraft_id, entry, replace=True)


def clear_ack(deployment_id: str, aircraft_id: str) -> None:
    _safe("acknowledgement", database.operator_state_delete, deployment_id, "ack", aircraft_id)


def save_story_event(deployment_id: str, event: dict[str, Any]) -> None:
    _safe("story", database.operator_state_put, deployment_id, "story", "", event, replace=False)


def save_flown(deployment_id: str, aircraft_id: str, run_id: str, aircraft_plan: Any, covering: Any = None) -> None:
    _safe("flown route", database.operator_state_put, deployment_id, "flown", aircraft_id, {"run_id": run_id, "aircraft": aircraft_plan.model_dump(mode="json"), "covering": covering}, replace=True)


def restore() -> dict[str, int]:
    """Fill the in-memory stores from the database. Returns how many items of each kind were restored."""
    from . import operator_control
    from .mission_planning.schemas import AircraftPlan
    counts = {"roles": 0, "ack": 0, "story": 0, "flown": 0}
    try:
        rows = database.operator_state_load(operator_control.STORY_MAX)
    except Exception:  # noqa: BLE001
        LOGGER.exception("operator state could not be read; starting with none")
        return counts
    with operator_control._lock:
        for row in rows:
            deployment_id, kind, key, data = row["deployment_id"], row["kind"], row["key"], row["data"]
            try:
                if kind == "roles" and isinstance(data, dict):
                    research_routes.ROLE_OVERRIDES[deployment_id] = {str(a): str(r) for a, r in data.items()}
                elif kind == "ack" and isinstance(data, dict):
                    operator_control._acks[(deployment_id, key)] = data
                elif kind == "story" and isinstance(data, dict):
                    items = operator_control._story.setdefault(deployment_id, [])
                    items.append(data)
                    del items[:-operator_control.STORY_MAX]
                elif kind == "flown" and isinstance(data, dict) and isinstance(data.get("run_id"), str):
                    operator_control._flown[(deployment_id, key)] = {"run_id": data["run_id"], "aircraft": AircraftPlan.model_validate(data["aircraft"]), "covering": data.get("covering")}
                else:
                    continue
                counts[kind] += 1
            except Exception:  # noqa: BLE001 - one unreadable item is skipped, the rest is restored
                LOGGER.exception("operator state item %s/%s could not be restored", kind, key)
    return counts
