"""Offline comparison of what happens to a lost aircraft's remaining waypoints: nothing, one hand-over, or the reallocation proposal.

Synthetic and software-only: straight legs at one constant speed, no wind, no battery model. It uses the SAME planning functions as the live proposal
(`reallocation.plan_allocation`), so it measures those rules, not a re-implementation.

  * none           - the lost aircraft's remaining waypoints are simply not visited.
  * hand-over      - the existing feature: the nearest standby on the ground flies the whole remaining route (none if there is no standby).
  * reallocation   - the proposal: standbys first, then aircraft flying their own route; at most 3; cheapest insertion.

Every taker needs TAKER_SWITCH_S before it moves towards new waypoints. Coverage counts waypoints visited before the loss plus the reassigned ones.
Time is from the loss to the last reassigned waypoint being visited. Extra distance is what takers fly beyond their own remaining route.

Run (seconds): python -m app.research.reallocation_eval
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any, Optional

import numpy as np

from ..config import MP_MAX_FLIGHT_DISTANCE_M, MP_MAX_FLIGHT_MINUTES
from ..mission_execution.items import MAX_ITEMS
from ..mission_planning.geometry import distance_m, from_enu
from ..reallocation import MAX_TAKERS, TAKER_SWITCH_S, path_length, plan_allocation

DOCS_DIR = Path(__file__).resolve().parents[2] / "docs"
SEED = 20261212
ORIGIN = (12.9716, 77.5946)
SPEED = 8.0
CASES = [(3, "standby"), (4, "standby"), (5, "standby"), (3, "mixed"), (4, "mixed"), (5, "mixed"), (3, "all_flying"), (4, "all_flying")]
CASE_TEXT = {"standby": "others on standby", "mixed": "one standby, the rest flying own routes", "all_flying": "no standby: all others flying"}
TRIALS = 400


def _geo(east: float, north: float) -> tuple[float, float]:
    return from_enu(ORIGIN, east, north)


def _route(rng: np.random.Generator) -> list[tuple[float, float]]:
    """4-10 waypoints ordered around their centre (a sensible survey-like loop, not a zigzag)."""
    count = int(rng.integers(4, 11))
    centre = rng.uniform(-300, 300, 2)
    points = centre + rng.uniform(-250, 250, (count, 2))
    order = np.argsort(np.arctan2(*(points - points.mean(axis=0)).T[::-1]))
    return [_geo(float(e), float(n)) for e, n in points[order]]


def _progress(route: list[tuple[float, float]], home: tuple[float, float], fraction: float) -> tuple[tuple[float, float], int]:
    """Where an aircraft is after flying `fraction` of home -> route -> home: (position, index of the next route waypoint)."""
    full = [home, *route, home]
    lengths = [distance_m(a, b) for a, b in zip(full, full[1:])]
    target = fraction * sum(lengths)
    done = 0.0
    for leg, length in enumerate(lengths):
        if done + length >= target and length > 0:
            f = (target - done) / length
            a, b = full[leg], full[leg + 1]
            return (a[0] + f * (b[0] - a[0]), a[1] + f * (b[1] - a[1])), min(leg, len(route))
        done += length
    return home, len(route)


def trial(rng: np.random.Generator, n: int, layout: str) -> Optional[dict[str, Any]]:
    homes = [_geo(8.0 * i, 0.0) for i in range(n)]
    lost_route = _route(rng)
    position, next_index = _progress(lost_route, homes[0], float(rng.uniform(0.1, 0.8)))
    remaining = lost_route[next_index:]
    if not remaining:
        return None
    total, visited = len(lost_route), next_index
    standbys = range(1, n) if layout == "standby" else (range(1, 2) if layout == "mixed" else range(0))
    others = []
    for k in range(1, n):
        battery = float(rng.uniform(45, 100))
        if k in standbys:
            others.append({"id": f"px4-{k + 1}", "standby": True, "position": homes[k], "own": [], "battery": battery})
        else:
            route = _route(rng)
            here, following = _progress(route, homes[k], float(rng.uniform(0.0, 0.8)))
            others.append({"id": f"px4-{k + 1}", "standby": False, "position": here, "own": route[following:], "home": homes[k], "battery": battery})

    result: dict[str, Any] = {"remaining": len(remaining), "total": total}
    result["none"] = {"coverage": visited / total, "time_s": None, "extra_m": 0.0, "covered": False}

    ready = [o for o in others if o["standby"]]
    if ready:
        taker = min(ready, key=lambda o: distance_m(o["position"], remaining[0]))
        flown = [taker["position"], *remaining, homes[0]]              # the hand-over flies the lost route to the LOST aircraft's landing
        to_last = path_length(flown[:-1])
        result["handover"] = {"coverage": 1.0, "time_s": TAKER_SWITCH_S + to_last / SPEED, "extra_m": path_length(flown), "covered": True, "takers": 1}
    else:
        result["handover"] = {"coverage": visited / total, "time_s": None, "extra_m": 0.0, "covered": False, "takers": 0}

    ordered = sorted(others, key=lambda o: (not o["standby"], distance_m(o["position"], remaining[0]), o["id"]))
    takers = []
    for other in ordered:
        route = [other["position"], *other["own"], other["home"]] if other["own"] else [other["position"], other["position"] if other["standby"] else other["home"]]
        takers.append({"aircraft_id": other["id"], "route": route, "speed_mps": SPEED, "endurance_s": other["battery"] / 100.0 * MP_MAX_FLIGHT_MINUTES * 60.0,
                       "max_items_left": MAX_ITEMS - 2 * (len(other["own"]) + 2), "max_distance_m": float(MP_MAX_FLIGHT_DISTANCE_M)})
    tasks = [{"index": next_index + i + 1, "waypoint_number": next_index + i + 2, "point": p} for i, p in enumerate(remaining)]
    allocation = plan_allocation(tasks, takers)
    assigned = {t["point"] for run in allocation["runs"] for t in tasks[run["start"]:run["end"]]}
    times, extra, delays = [], 0.0, []
    before = {t["aircraft_id"]: path_length(t["route"]) for t in takers}
    for key in {run["taker"] for run in allocation["runs"]}:
        route = allocation["routes"][key]
        along = 0.0
        last_task = 0.0
        for a, b in zip(route, route[1:]):
            along += distance_m(a, b)
            if b in assigned:
                last_task = along
        times.append(TAKER_SWITCH_S + last_task / SPEED)
        added = path_length(route) - before[key]
        extra += added
        if any(o["id"] == key and o["own"] for o in others):
            delays.append(added / SPEED)
    result["reallocation"] = {"coverage": (visited + len(assigned)) / total, "time_s": max(times) if times else None, "extra_m": extra, "covered": len(assigned) == len(remaining),
                              "takers": len(times), "own_delay_s": max(delays) if delays else 0.0, "limit_hit": bool(allocation["uncovered_runs"])}
    return result


def run(trials: int = TRIALS, seed: int = SEED) -> dict[str, Any]:
    out: dict[str, Any] = {"note": "Synthetic kinematic comparison (straight legs, constant 8 m/s, no wind, no battery model). Software only; not flight evidence.",
                           "setup": {"trials_per_case": trials, "seed": seed, "speed_mps": SPEED, "switch_delay_s": TAKER_SWITCH_S, "max_takers": MAX_TAKERS}, "cases": []}
    for index, (n, layout) in enumerate(CASES):
        rng = np.random.default_rng([seed, index])
        rows = []
        while len(rows) < trials:
            row = trial(rng, n, layout)
            if row is not None:
                rows.append(row)
        case: dict[str, Any] = {"aircraft": n, "layout": layout, "text": CASE_TEXT[layout], "remaining_waypoints_median": float(np.median([r["remaining"] for r in rows]))}
        for strategy in ("none", "handover", "reallocation"):
            values = [r[strategy] for r in rows]
            times = [v["time_s"] for v in values if v["time_s"] is not None]
            case[strategy] = {"coverage_mean": round(float(np.mean([v["coverage"] for v in values])), 3), "all_covered_share": round(float(np.mean([v["covered"] for v in values])), 3),
                              "time_median_s": round(float(np.median(times)), 1) if times else None, "extra_distance_mean_m": round(float(np.mean([v["extra_m"] for v in values])), 0)}
        both = [(r["handover"], r["reallocation"]) for r in rows if r["handover"]["time_s"] is not None and r["reallocation"]["time_s"] is not None]
        case["reallocation_vs_handover"] = None if not both else {
            "faster_share": round(float(np.mean([b["time_s"] < a["time_s"] - 1.0 for a, b in both])), 3),
            "slower_share": round(float(np.mean([b["time_s"] > a["time_s"] + 1.0 for a, b in both])), 3),
            "flies_more_share": round(float(np.mean([b["extra_m"] > a["extra_m"] + 1.0 for a, b in both])), 3)}
        case["own_mission_delay_median_s"] = round(float(np.median([r["reallocation"]["own_delay_s"] for r in rows])), 1)
        case["limit_hit_share"] = round(float(np.mean([r["reallocation"]["limit_hit"] for r in rows])), 3)
        out["cases"].append(case)
    return out


def markdown(results: dict[str, Any]) -> str:
    pct = lambda v: "-" if v is None else f"{100 * v:.0f}%"
    num = lambda v: "-" if v is None else f"{v:.0f}"
    lines = ["# Reallocation comparison (generated by `python -m app.research.reallocation_eval`)", "", results["note"], "",
             f"{results['setup']['trials_per_case']} random cases per row, seed {results['setup']['seed']}. One aircraft is lost at 10-80% of its route.", "",
             "| fleet | layout | coverage: none | hand-over | reallocation | time to finish the lost waypoints (s, median): hand-over / reallocation | extra distance (m, mean): hand-over / reallocation | reallocation faster / slower than hand-over | delay to takers' own mission (s, median) |",
             "|---|---|---|---|---|---|---|---|---|"]
    for c in results["cases"]:
        versus = c["reallocation_vs_handover"]
        lines.append(f"| {c['aircraft']} | {c['text']} | {pct(c['none']['coverage_mean'])} | {pct(c['handover']['coverage_mean'])} | {pct(c['reallocation']['coverage_mean'])} | "
                     f"{num(c['handover']['time_median_s'])} / {num(c['reallocation']['time_median_s'])} | {num(c['handover']['extra_distance_mean_m']) if c['handover']['time_median_s'] else '-'} / {num(c['reallocation']['extra_distance_mean_m'])} | "
                     f"{'-' if versus is None else pct(versus['faster_share']) + ' / ' + pct(versus['slower_share'])} | {num(c['own_mission_delay_median_s'])} |")
    lines += ["", f"Share of cases where a limit (items, distance, endurance estimate) left waypoints uncovered: {', '.join(pct(c['limit_hit_share']) for c in results['cases'])} (rows in order). "
              "Routes of a few kilometres never reach the 300-minute planning endurance, so these cases do not exercise that rule; the unit tests do.", ""]
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, default=DOCS_DIR / "reallocation_results")
    parser.add_argument("--trials", type=int, default=TRIALS)
    args = parser.parse_args(argv)
    results = run(args.trials)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.with_name(args.out.name + ".json").write_text(json.dumps(results, indent=1), encoding="utf-8")
    args.out.with_name(args.out.name + "_tables.md").write_text(markdown(results), encoding="utf-8")
    print(markdown(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
