"""Detector evaluation (synthetic only): simulator limits, split hygiene and the metric definitions."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.research import detector_eval as d
from app.research.threat_data import DT, _pattern


def test_the_kinematic_track_holds_its_speed_and_never_exceeds_the_acceleration_limit():
    for speed in (5.0, 30.0, 60.0):
        _, points = _pattern(np.random.default_rng(4))
        xy = d.kinematic_track(d.scaled_path(points, speed, 150.0), speed, 150.0)
        velocity = np.diff(xy, axis=0) / DT
        ground = np.linalg.norm(velocity, axis=1)
        assert ground[0] <= d.MAX_ACCEL_MPS2 * DT                                   # starts from rest
        assert np.median(ground[40:]) == pytest.approx(speed, rel=0.15 if speed > 45 else 0.05)   # corners cost a little speed at 60 m/s
        accel = np.linalg.norm(np.diff(velocity, axis=0), axis=1) / DT
        assert accel.max() <= d.MAX_ACCEL_MPS2 + 1e-6


def test_heldout_and_extension_flights_never_share_a_seed_or_an_id_and_fast_and_slow_differ_only_in_speed(tmp_path):
    fast = d.generate_extension(tmp_path / "fast", d.FAST_SPEEDS, "XF", flights_per_cell=1)
    slow = d.generate_extension(tmp_path / "slow", d.SLOW_SPEEDS, "XS", flights_per_cell=1)
    held = d.generate_heldout(tmp_path / "held", attacked_per_type=1, clean_flights=1, speeds=(10.0, 90.0))
    f, s, h = (pd.read_csv(tmp_path / name / "flights.csv") for name in ("fast", "slow", "held"))
    assert fast["total_flights"] == slow["total_flights"] and held["total_flights"] == 2 * (1 + len(d.HELDOUT_TYPES))
    assert list(f.seed) == list(s.seed) and list(f.cell) == list(s.cell) and list(f.attack) == list(s.attack)   # paired control
    assert f.speed_mps.max() > 17.0 and s.speed_mps.max() <= 17.0
    assert not set(h.seed) & set(f.seed) and not set(h.flight_id) & (set(f.flight_id) | set(s.flight_id))
    assert set(h.split) == {"heldout"} and set(f.split) <= {"train", "val"}
    assert set(h[h.extrapolation].speed_mps) == {90.0}


def test_combining_refuses_colliding_flight_ids(tmp_path):
    d.generate_extension(tmp_path / "a", d.SLOW_SPEEDS, "XA", flights_per_cell=1)
    with pytest.raises(ValueError, match="collide"):
        d.combine_datasets(tmp_path / "a", tmp_path / "a", tmp_path / "out")


def _frame(attacked_rows: range, flagged: list[int], n: int = 120) -> pd.DataFrame:
    t = np.arange(n) * DT
    attacked = np.zeros(n, dtype=bool)
    attacked[list(attacked_rows)] = True
    frame = pd.DataFrame({"flight_id": "F1", "aircraft_id": "px4-1", "t": t, "is_attacked": attacked})
    frame["recovery"] = (~attacked) & (t > t[attacked_rows[-1]]) & (t <= t[attacked_rows[-1]] + d.RECOVERY_S)
    frame["eval_type"] = np.where(attacked, "jump", "")
    frame["speed_group"] = "10"
    frame["score"] = 0.0
    frame.loc[flagged, "score"] = 1.0
    return frame


def test_a_detection_needs_an_alert_that_starts_inside_the_attack_window_and_false_alarms_are_counted_on_attack_free_rows():
    frame = _frame(range(20, 40), [24, 25, 26, 100, 101, 102])
    out = d.score_detectors(frame, {"x": {"score": frame["score"].to_numpy(), "threshold": 0.5}}, "speed_group")["x"]["10"]
    jump = out["by_type"]["jump"]
    assert jump["detected"] == 1 and jump["ttd_median_s"] == pytest.approx((26 - 20) * DT)   # 3 samples in a row: alert at the 3rd
    assert out["false_alarms"] == 1                                                         # rows 100-102 are attack-free (after recovery)
    # an alert that was already running before the attack does not count as a detection
    ongoing = _frame(range(20, 40), list(range(10, 40)))
    out = d.score_detectors(ongoing, {"x": {"score": ongoing["score"].to_numpy(), "threshold": 0.5}}, "speed_group")["x"]["10"]
    assert out["by_type"]["jump"]["detected"] == 0 and out["false_alarms"] == 1


def test_rules_take_their_scale_from_attack_free_training_rows_and_one_threshold_from_validation():
    rng = np.random.default_rng(1)
    def part(n_flights: int, attacked: bool) -> pd.DataFrame:
        rows = []
        for f in range(n_flights):
            t = np.arange(200) * DT
            res = np.abs(rng.normal(1.0, 0.2, 200))
            hit = np.zeros(200, dtype=bool)
            if attacked and f % 2 == 0:
                hit[100:140] = True
                res[100:140] += 8.0
            rows.append(pd.DataFrame({"flight_id": f"F{f}{attacked}", "aircraft_id": "px4-1", "t": t, "res_pos_w10": res,
                                      "res_vel": np.abs(rng.normal(0.1, 0.02, 200)), "innov_ratio": res, "is_attacked": hit}))
        frame = pd.concat(rows, ignore_index=True)
        frame["recovery"] = False
        return frame
    train, val = part(6, False), part(8, True)
    rules = d.tune_rules(train, val, 1.0)
    assert [rule.name for rule in rules] == ["rule_residual", "rule_zscore", "rule_cusum"]
    residual = rules[0]
    assert residual.parameters["res_pos_w10_p99_m"] == pytest.approx(float(train["res_pos_w10"].quantile(0.99)), rel=1e-3)
    assert all(np.isfinite(rule.threshold) for rule in rules)
    flagged = residual.score(val) >= residual.threshold
    assert flagged[val["is_attacked"].to_numpy()].mean() > 0.9


def test_the_cli_refuses_to_write_over_the_existing_model_folder():
    with pytest.raises(SystemExit):
        d.main(["--work-dir", str(d.ARTIFACT_DIR)])


def test_time_to_level_is_measured_from_the_attack_start_and_a_level_raised_before_the_attack_is_flagged():
    frame = _frame(range(40, 80), [])
    confidence = np.zeros(len(frame))
    confidence[45:] = 0.35                     # Watch 2.5 s after the start
    confidence[50:] = 0.9                      # Confirmed 5 s after the start
    detectors = {"m": {"score": frame["score"].to_numpy(), "threshold": 0.5, "confidence": confidence}}
    entry = d.score_detectors(frame, detectors, "speed_group")["m"]["10"]["by_type"]["jump"]
    assert entry["watch_median_s"] == pytest.approx(2.5) and entry["confirmed_median_s"] == pytest.approx(5.0)
    assert entry["watch_already_before_attack"] == 0.0
    confidence[30:40] = 0.4                    # already at Watch in the 10 s before the attack
    entry = d.score_detectors(frame, detectors, "speed_group")["m"]["10"]["by_type"]["jump"]
    assert entry["watch_already_before_attack"] == 1.0
