"""Cooperative cross-check: SIMULATED inter-aircraft ranging against GPS-implied distances (unit, live route, offline smoke)."""
from __future__ import annotations

import inspect
import json
import math
from pathlib import Path

import numpy as np
import pytest

from app import research_routes
from app.research import cross_check as cc
from app.research import live_inputs, suggestions

from test_live_threat import LAT0, LON0, feed, truth


def reported(east: float, north: float, ve: float = 0.0, vn: float = 0.0, sigma: float = 1.0, age: float = 0.0) -> cc.Reported:
    return cc.Reported(np.array([east, north, 30.0]), np.array([ve, vn, 0.0]), sigma, age)


def exact(truths: dict[str, tuple[float, float, float]]) -> cc.RangeSet:
    return cc.SimulatedRanging(cc.RangingConfig(sigma_m=0.0, dropout=0.0), seed=1).measure(truths)


TRUTH3 = {"px4-1": (0.0, 0.0, 30.0), "px4-2": (40.0, 0.0, 30.0), "px4-3": (0.0, 60.0, 30.0)}


# --- the simulated sensor -------------------------------------------------------------------------------------------------
def test_simulated_ranging_noise_dropouts_and_range_limit():
    far = {"px4-1": (0.0, 0.0, 0.0), "px4-2": (100.0, 0.0, 0.0), "px4-3": (2500.0, 0.0, 0.0)}
    ranges = exact(far)
    assert ranges.ranges == {("px4-1", "px4-2"): 100.0, ("px4-2", "px4-3"): 2400.0} or ranges.ranges[("px4-1", "px4-2")] == 100.0
    assert ranges.missing[("px4-1", "px4-3")] == "out_of_range" and ranges.missing[("px4-2", "px4-3")] == "out_of_range"
    dropped = cc.SimulatedRanging(cc.RangingConfig(dropout=1.0), seed=2).measure(far)
    assert dropped.ranges == {} and dropped.missing[("px4-1", "px4-2")] == "dropout"
    noisy = cc.SimulatedRanging(seed=3)
    samples = [noisy.measure({"a": (0, 0, 0), "b": (100, 0, 0)}).ranges.get(("a", "b")) for _ in range(4000)]
    values = np.array([x for x in samples if x is not None])
    assert 0.95 * 4000 < len(values) < 0.995 * 4000                        # about 2% dropouts
    assert abs(values.mean() - 100.0) < 0.1 and 0.9 < values.std() < 1.1  # sigma 1 m
    assert (cc.RANGING_SIGMA_M, cc.RANGING_DROPOUT, cc.RANGING_MAX_RANGE_M) == (1.0, 0.02, 2000.0)


def test_the_detector_never_receives_a_true_position():
    """Only the simulated sensor takes truth. The detector functions take reported GPS and per-pair distances, nothing else."""
    assert list(inspect.signature(cc.fleet_check).parameters) == ["reported", "ranges", "sigma_r", "max_range_m"]
    assert list(inspect.signature(cc.pair_check).parameters) == ["a", "b", "measured", "sigma_r"]
    assert [f for f in cc.Reported.__dataclass_fields__] == ["position", "velocity", "sigma_m", "age_s"]
    assert [f for f in cc.RangeSet.__dataclass_fields__] == ["ranges", "missing"]
    assert "SIMULATED" in cc.SIMULATED_RANGING_NOTE and "never sees an aircraft's own true position" in cc.SIMULATED_RANGING_NOTE
    assert "SIMULATED" in (cc.__doc__ or "") and "never" in (cc.__doc__ or "")


# --- pairs, attribution, blind spots ---------------------------------------------------------------------------------------
def test_consistent_fleet_scores_low_and_a_moved_aircraft_is_attributed_with_a_reason():
    honest = {key: reported(x, y) for key, (x, y, _z) in TRUTH3.items()}
    checks = cc.fleet_check(honest, exact(TRUTH3), sigma_r=1.0)
    assert all(check["score"] < 0.01 for check in checks.values())
    spoofed = dict(honest, **{"px4-1": reported(-38.0, 0.0)})                 # px4-1 reports 38 m west of where it is
    checks = cc.fleet_check(spoofed, exact(TRUTH3), sigma_r=1.0)
    assert checks["px4-1"]["score"] > 5 and checks["px4-1"]["attributable"]          # the smaller change: 11 m to px4-3 (z 6.4)
    assert checks["px4-2"]["score"] < 0.01 and checks["px4-3"]["score"] < 0.01   # the lower median keeps the innocent ones low
    text = cc.reason_text("px4-1", checks["px4-1"]["headline"], True)
    assert text.startswith("distance to px4-") and "from its GPS-implied value" in text
    pair = next(p for p in checks["px4-1"]["pairs"] if p["peer"] == "px4-2")
    assert pair["difference_m"] == pytest.approx(-38.0) and pair["measured_m"] == pytest.approx(40.0) and pair["gps_implied_m"] == pytest.approx(78.0)
    assert "differs by 38 m" in cc.reason_text("px4-1", pair, True)


def test_two_aircraft_cannot_be_told_apart_and_whole_fleet_offsets_are_invisible():
    two = {"px4-1": (0.0, 0.0, 30.0), "px4-2": (40.0, 0.0, 30.0)}
    checks = cc.fleet_check({"px4-1": reported(-38.0, 0.0), "px4-2": reported(40.0, 0.0)}, exact(two))
    assert checks["px4-1"]["score"] == checks["px4-2"]["score"] > 10
    assert not checks["px4-1"]["attributable"] and not checks["px4-2"]["attributable"]
    assert "cannot tell which of the two is wrong" in cc.reason_text("px4-2", checks["px4-2"]["headline"], False)
    shifted = {key: reported(x + 500.0, y - 300.0) for key, (x, y, _z) in TRUTH3.items()}   # the same offset on every aircraft
    assert all(check["score"] < 0.01 for check in cc.fleet_check(shifted, exact(TRUTH3)).values())
    # mirror image of px4-1 across the line through px4-2 and px4-3 keeps both distances: a strong attacker the cross-check cannot see
    p1, p2, p3 = (np.array(TRUTH3[k][:2]) for k in ("px4-1", "px4-2", "px4-3"))
    u = (p3 - p2) / np.linalg.norm(p3 - p2)
    along = np.dot(p1 - p2, u) * u
    mirror = p2 + along - (p1 - p2 - along)
    assert np.linalg.norm(mirror - p1) > 40
    blind = dict({key: reported(x, y) for key, (x, y, _z) in TRUTH3.items()}, **{"px4-1": reported(*mirror)})
    assert all(check["score"] < 0.01 for check in cc.fleet_check(blind, exact(TRUTH3)).values())


def test_gps_age_is_propagated_and_timing_widens_sigma():
    truths = {"px4-1": (0.0, 0.0, 30.0), "px4-2": (50.0, 0.0, 30.0)}
    # px4-1's GPS sample is 0.5 s old while it flies east at 10 m/s: it reported -5 m; propagated it agrees
    late = {"px4-1": reported(-5.0, 0.0, ve=10.0, age=0.5), "px4-2": reported(50.0, 0.0)}
    check = cc.fleet_check(late, exact(truths))["px4-1"]["pairs"][0]
    assert abs(check["difference_m"]) < 1e-6
    assert check["sigma_m"] > math.sqrt(1 + 1 + 1)                          # the range rate adds a timing term


def test_one_dropped_distance_does_not_blame_an_innocent_aircraft_for_3_seconds():
    ranges = exact(TRUTH3)
    spoofed = {key: reported(x, y) for key, (x, y, _z) in TRUTH3.items()}
    spoofed["px4-1"] = reported(-38.0, 0.0)
    del ranges.ranges[("px4-2", "px4-3")]
    ranges.missing[("px4-2", "px4-3")] = "dropout"
    checks = cc.fleet_check(spoofed, ranges)
    assert checks["px4-2"]["score"] > 10 and checks["px4-2"]["attributable"]   # this instant only the bad pair is left
    t = np.arange(0.0, 6.0, 0.5)
    score = np.where(t == 3.0, 40.0, 0.1)                                     # one bad instant among good ones
    assert np.nanmax(cc.sustained_scores(t, score)) < 1.0                     # the 3 s minimum does not let it through


# --- persistence, probability, fusion ---------------------------------------------------------------------------------------
def test_sustained_scores_need_3_seconds_and_restart_after_a_hole():
    t = np.array([0.0, 1.0, 2.0, 3.0, 4.0, 12.0, 13.0, 14.0, 15.0])
    out = cc.sustained_scores(t, np.full(len(t), 5.0))
    assert np.isnan(out[:3]).all() and out[3] == 5.0 and out[4] == 5.0
    assert np.isnan(out[5:8]).all() and out[8] == 5.0                         # 8 s hole: the 3 s start again


def test_probability_scale_and_the_approved_caps():
    zw = cc.Z_WATCH
    assert cc.probability(zw) == pytest.approx(suggestions.SUGGEST_WATCH) and cc.probability(2 * zw) == pytest.approx(suggestions.SUGGEST_ACT)
    assert cc.probability(0.0) == 0.0 and cc.probability(None) is None and cc.probability(1000 * zw) <= cc.P_MAX
    values = [cc.probability(z) for z in np.linspace(0, 10 * zw, 50)]
    assert values == sorted(values)
    assert np.allclose(cc.probability_array(np.array([0.5 * zw, zw, 1.5 * zw, 4 * zw])), [cc.probability(x) for x in (0.5 * zw, zw, 1.5 * zw, 4 * zw)], atol=1e-3)
    # alone: at most Suspected
    alone = cc.fuse(0.05, 0.95, True, "on")
    assert alone["probability"] == cc.CAP_ALONE and suggestions.level_for(alone["probability"]) == "suspected" and alone["source"] == "cross_check"
    # Confirmed needs the model at Watch or above
    assert suggestions.level_for(cc.fuse(0.35, 0.95, True, "on")["probability"]) == "confirmed"
    # two aircraft: at most Watch, whatever the model says on its own
    two = cc.fuse(0.05, 0.95, False, "on")
    assert suggestions.level_for(two["probability"]) == "watch" and two["cap"] == "two_aircraft"
    assert cc.fuse(0.9, 0.95, False, "on")["probability"] == 0.9                # the model's own value is never lowered
    assert cc.fuse(0.05, 0.95, True, "evidence") == {"probability": 0.05, "source": "model", "cap": None, "capped": False}
    assert cc.fuse(0.05, None, True, "on")["probability"] == 0.05
    assert np.allclose(cc.fuse_array(np.array([0.05, 0.35, 0.05]), np.array([0.95, 0.95, 0.95]), np.array([True, True, False])),
                       [cc.CAP_ALONE, 0.95, cc.CAP_TWO_AIRCRAFT])


def test_switch(monkeypatch):
    for value, expected in (("", "evidence"), ("nonsense", "evidence"), ("on", "on"), ("1", "on"), ("off", "off"), ("0", "off"), ("false", "off"), ("evidence", "evidence"), ("EVIDENCE-ONLY", "evidence")):
        monkeypatch.setenv("TRINETRA_CROSS_CHECK", value)
        assert cc.mode() == expected
    monkeypatch.delenv("TRINETRA_CROSS_CHECK")
    assert cc.mode() == "evidence"                # the default never changes a level


# --- live tick ------------------------------------------------------------------------------------------------------------
def pose(name: str, x: float, y: float, age: float = 0.1, status: str = "connected") -> dict:
    return {"model_name": name, "status": status, "telemetry_age_seconds": age, "position_m": {"x": x, "y": y, "z": 30.0}}


def test_live_check_states_one_aircraft_stale_link_and_warm_up():
    ranging, tracker = cc.SimulatedRanging(cc.RangingConfig(sigma_m=0.0, dropout=0.0), seed=1), cc.CrossCheckTracker()
    one = cc.live_check({"px4-1": {"reported": reported(0, 0)}}, {"x500_0": pose("x500_0", 0, 0)}, ranging, tracker, 0.0, "on")
    assert one["px4-1"]["state"] == "inactive" and "at least two aircraft" in one["px4-1"]["inactive_reason"]
    entries = {"px4-1": {"reported": reported(-38, 0)}, "px4-2": {"reported": reported(40, 0)}, "px4-3": {"reported": reported(0, 60)},
               "px4-4": {"reported": None, "why": "telemetry link not connected"}}
    poses = {"x500_0": pose("x500_0", 0, 0), "x500_1": pose("x500_1", 40, 0), "x500_2": pose("x500_2", 0, 60), "x500_3": pose("x500_3", 9, 9)}
    stale = cc.live_check(entries, dict(poses, x500_2=pose("x500_2", 0, 60, age=2.5)), ranging, tracker, 0.0, "on")
    assert stale["px4-3"]["state"] == "inactive" and "link stale" in stale["px4-3"]["inactive_reason"]
    assert stale["px4-4"]["inactive_reason"] == "telemetry link not connected"
    assert stale["px4-1"]["state"] == "warming_up" and stale["px4-1"]["attributable"] is False      # two usable aircraft only
    tracker.clear()
    for now in (0.0, 1.0, 2.0):
        out = cc.live_check(entries, poses, ranging, tracker, now, "on")
        assert out["px4-1"]["state"] == "warming_up" and out["px4-1"]["probability"] is None
    out = cc.live_check(entries, poses, ranging, tracker, 3.0, "on")
    assert out["px4-1"]["state"] == "active" and out["px4-1"]["attributable"] and out["px4-1"]["probability"] >= suggestions.SUGGEST_ACT
    assert out["px4-1"]["reason"].startswith("distance to px4-") and out["px4-1"]["simulated_ranging"] is True
    assert out["px4-2"]["probability"] < suggestions.SUGGEST_WATCH and out["px4-2"]["reason"] is None
    assert out["px4-1"]["pairs"][0]["z"] > 10 and set(out["px4-1"]["pairs"][0]) == {"peer", "measured_m", "gps_implied_m", "difference_m", "z"}


def test_live_check_uses_only_reported_positions_for_the_detector(monkeypatch):
    seen = {}
    original = cc.fleet_check

    def spy(reported_states, ranges, sigma_r, max_range_m):
        seen["reported"] = {key: value.position.tolist() for key, value in reported_states.items()}
        seen["ranges"] = ranges
        return original(reported_states, ranges, sigma_r, max_range_m)

    monkeypatch.setattr(cc, "fleet_check", spy)
    entries = {"px4-1": {"reported": reported(-38, 0)}, "px4-2": {"reported": reported(40, 0)}, "px4-3": {"reported": reported(0, 60)}}
    poses = {"x500_0": pose("x500_0", 1000, 1000), "x500_1": pose("x500_1", 1040, 1000), "x500_2": pose("x500_2", 1000, 1060)}
    cc.live_check(entries, poses, cc.SimulatedRanging(seed=4), cc.CrossCheckTracker(), 0.0, "on")
    assert seen["reported"]["px4-1"][:2] == [-38.0, 0.0]                       # the GPS report, never the pose (1000, 1000)
    assert all(isinstance(value, float) for value in seen["ranges"].ranges.values())


# --- through the live route ----------------------------------------------------------------------------------------------
class FakePoses:
    def __init__(self, models):
        self.models = models

    def snapshot(self, include_trails=False):
        return {"models": self.models}


@pytest.fixture
def fleet(monkeypatch):
    from app.telemetry.px4 import Px4TelemetryStore
    store = Px4TelemetryStore(stale_after_seconds=60.0, disconnected_after_seconds=120.0)
    for name, value in (("telemetry_store", store), ("_live_cache", {}), ("_live_last", {}), ("_roles_cache", {}),
                        ("INPUT_MAX_AGE_S", {kind: 60.0 for kind in research_routes.INPUT_MAX_AGE_S}),
                        ("_ranging", cc.SimulatedRanging(seed=11)), ("_cross_tracker", cc.CrossCheckTracker())):
        monkeypatch.setattr(research_routes, name, value)
    return store


def _fleet_poses(duration: float, east_offsets: dict[str, float]) -> FakePoses:
    north, east, _vn, _ve = truth(duration)
    return FakePoses([pose(f"x500_{int(key[4:]) - 1}", east + offset, north) for key, offset in east_offsets.items()])


def test_live_route_fuses_the_cross_check_and_keeps_the_model_value(fleet, model_dir, monkeypatch):
    monkeypatch.setenv("TRINETRA_CROSS_CHECK", "on")
    duration, offsets = 60.0, {"px4-1": 0.0, "px4-2": 30.0, "px4-3": 60.0}
    for key, offset in offsets.items():
        jump = -45.0 if key == "px4-1" else 0.0          # 45 m west: every distance to it grows by about 45 m
        feed(fleet, int(key[4:]), duration, gps_offset=lambda t, o=offset, j=jump: (0.0, o + (j if t > duration - 8.0 else 0.0)))
    monkeypatch.setattr(research_routes, "pose_store", _fleet_poses(duration, offsets))
    clock = iter([100.0, 101.0, 102.0, 103.0, 104.0])
    monkeypatch.setattr(research_routes, "_clock", lambda: next(clock))
    for _ in range(4):
        payload = research_routes.compute_live(fleet, {"px4-1": "primary", "px4-2": "standby", "px4-3": "standby"})
    rows = {row["aircraft_id"]: row for row in payload["aircraft"]}
    first = rows["px4-1"]["assessment"]
    assert payload["cross_check"]["simulated_ranging"] is True and payload["cross_check"]["mode"] == "on"
    block = first["cross_check"]
    assert block["state"] == "active" and block["attributable"] and block["fleet_size"] == 3 and block["probability"] >= suggestions.SUGGEST_ACT
    assert "differs by 4" in block["reason"] and "GPS-implied" in block["reason"]
    assert first["model_probability"] == first["anomaly_confidence"]
    assert first["monitor_probability"] >= first["anomaly_confidence"] and first["monitor_probability"] >= min(block["probability"], cc.CAP_ALONE) - 1e-9
    for innocent in ("px4-2", "px4-3"):
        assert rows[innocent]["assessment"]["cross_check"]["probability"] < suggestions.SUGGEST_WATCH
    if first["probability_source"] == "cross_check":
        assert first["evidence"][0]["feature"] == "cross_check" and first["evidence"][0]["text"].startswith("Cross-check (simulated ranging)")
    monkeypatch.delenv("TRINETRA_CROSS_CHECK")                  # the default: the same finding is shown, the level is the model's alone
    monkeypatch.setattr(research_routes, "_clock", lambda: 105.0)
    again = research_routes.compute_live(fleet, {"px4-1": "primary", "px4-2": "standby", "px4-3": "standby"})
    shown = {row["aircraft_id"]: row for row in again["aircraft"]}["px4-1"]["assessment"]
    assert again["cross_check"]["mode"] == "evidence" and shown["cross_check"]["probability"] >= suggestions.SUGGEST_ACT
    assert shown["probability_source"] == "model" and shown["monitor_probability"] == shown["anomaly_confidence"]
    assert any("evidence only" in item["text"] for item in shown["evidence"] if item["feature"] == "cross_check")


def test_parked_aircraft_act_as_references_so_one_flying_aircraft_can_be_checked(fleet, model_dir, monkeypatch):
    duration, offsets = 60.0, {"px4-1": 0.0, "px4-2": 30.0, "px4-3": 60.0}
    feed(fleet, 1, duration, gps_offset=lambda t: (0.0, -45.0 if t > duration - 8.0 else 0.0))       # px4-1 flies, its GPS moved 45 m west
    north, east, _vn, _ve = truth(duration)
    for key in ("px4-2", "px4-3"):                                                                        # parked beside it: disarmed, GPS fix
        feed(fleet, int(key[4:]), 5.0, armed=False)
        lat, lon = LAT0 + math.degrees(north / live_inputs.EARTH_RADIUS_M), LON0 + math.degrees((east + offsets[key]) / (live_inputs.EARTH_RADIUS_M * math.cos(math.radians(LAT0))))
        fleet._vehicles[key]["gps_raw"].update(latitude=lat, longitude=lon, altitude_m=500.0)
    monkeypatch.setattr(research_routes, "pose_store", _fleet_poses(duration, offsets))
    clock = iter([100.0, 101.0, 102.0, 103.0, 104.0])
    monkeypatch.setattr(research_routes, "_clock", lambda: next(clock))
    for _ in range(4):
        payload = research_routes.compute_live(fleet, {"px4-1": "primary"})
    rows = {row["aircraft_id"]: row for row in payload["aircraft"]}
    block = rows["px4-1"]["assessment"]["cross_check"]
    assert block["fleet_size"] == 3 and block["attributable"] and block["probability"] >= suggestions.SUGGEST_ACT, block
    assert rows["px4-2"]["assessment"] is None and rows["px4-2"]["cross_check"]["probability"] < suggestions.SUGGEST_WATCH


def test_live_route_without_poses_or_switched_off_is_the_model_alone(fleet, model_dir, monkeypatch):
    for system_id in (1, 2):
        feed(fleet, system_id, 40.0)
    monkeypatch.setattr(research_routes, "pose_store", None)
    row = research_routes.compute_live(fleet, {})["aircraft"][0]
    assert row["cross_check"]["state"] == "inactive" and "no simulator pose source" in row["cross_check"]["inactive_reason"]
    assert row["assessment"]["monitor_probability"] == row["assessment"]["anomaly_confidence"]
    monkeypatch.setenv("TRINETRA_CROSS_CHECK", "off")
    research_routes._live_cache.clear()
    off = research_routes.compute_live(fleet, {})
    assert off["cross_check"]["mode"] == "off" and off["aircraft"][0]["assessment"]["cross_check"] is None
    assert off["aircraft"][0]["assessment"]["monitor_probability"] == off["aircraft"][0]["assessment"]["anomaly_confidence"]


# --- offline evaluation --------------------------------------------------------------------------------------------------
def test_offline_cross_check_evaluation_smoke():
    from app.research import cross_check_eval as ev
    fleet_flight = ev.simulate_fleet("t", "val", 4242, 3, "formation", "offset", "high")
    again = ev.simulate_fleet("t", "val", 4242, 3, "formation", "offset", "high")
    assert np.array_equal(fleet_flight.flight.aircraft[0].gps.position, again.flight.aircraft[0].gps.position)   # deterministic
    scores, attributable, sustained = ev.cross_scores(fleet_flight, 1.0, np.random.default_rng(1))
    attacked = fleet_flight.flight.aircraft[0].truth.is_attacked
    assert attacked.any() and np.nanmax(sustained[0][attacked]) > cc.Z_WATCH and attributable[0].all()
    assert np.nanmax(sustained[1]) < cc.Z_WATCH and np.nanmax(sustained[2]) < cc.Z_WATCH
    strong = ev.simulate_fleet("s", "val", 4243, 3, "formation", "keep_all_ranges", "none")
    assert strong.meta["median_displacement_m"] > 0 and strong.flight.aircraft[0].truth.is_attacked.any()


def test_published_results_match_the_module_constant():
    path = Path(__file__).resolve().parents[1] / "docs" / "cross_check_results.json"
    results = json.loads(path.read_text(encoding="utf-8"))
    assert results["tuning"]["z_watch"] == cc.Z_WATCH
    assert "SIMULATED" in results["note"] and results["model"]["label"] == "reproduction of the current detector (M0)"
    assert results["decision"]["evidence_only"] is True and "/Users/" not in path.read_text(encoding="utf-8")
