"""Unit tests for Discovery Mode pure logic (continuous RPM calibration)."""

from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))
from typing import List, Optional, Tuple

from viscometry.discovery.mode import (
    _ladder_fields_from_converged,
    discover_rpm,
    is_discovery_success,
    load_discovery_config,
)
from viscometry.discovery.types import DiscoveryConfig
from viscometry.discovery.rpm_calibration import (
    A_CAL,
    B_CAL,
    TARGET_TORQUE_REF,
    clamp_hardware_rpm,
    eta_from_rpm_torque,
    format_rpm,
    initial_rpm_for_discovery,
    round_rpm_2dp,
    rpm_for_target_torque,
    suggest_next_rpm_continuous,
)


def _assert_rpm_is_2dp(test_case, rpm):
    test_case.assertEqual(rpm, round(float(rpm), 2))


def _default_cfg(**overrides) -> DiscoveryConfig:
    base = dict(
        k_bulk=1e-3,
        target_torque=30.0,
        torque_window=(25.0, 35.0),
        hit_point_offset_mm=0.35,
        valid_rpms=(0.5, 1.0, 2.0, 5.0, 10.0),
        max_iterations=4,
        a_cal=A_CAL,
        b_cal=B_CAL,
        rpm_min=0.1,
        rpm_max=200.0,
        discovery_stage2_enabled=False,
    )
    base.update(overrides)
    return DiscoveryConfig(**base)


class PowerLawFakeProbe:
    """Returns torque = k * rpm^n (deterministic ladder testing)."""

    def __init__(self, k: float = 8.0, n: float = 1.0):
        self.k = k
        self.n = n
        self.calls: List[Tuple[int, float, float]] = []

    def __call__(self, cell_id: int, z_mm: float, rpm: float) -> Optional[float]:
        self.calls.append((cell_id, z_mm, rpm))
        if rpm <= 0:
            return None
        return float(self.k * (rpm ** self.n))


class TestPowerLawCalibration(unittest.TestCase):
    def test_round_rpm_2dp(self):
        self.assertEqual(round_rpm_2dp(7.3456), 7.35)
        self.assertEqual(round_rpm_2dp(10.0), 10.0)

    def test_format_rpm(self):
        self.assertEqual(format_rpm(0.1), "0.10")
        self.assertEqual(format_rpm(7.3456), "7.35")
        self.assertEqual(format_rpm(120), "120.00")

    def test_rpm_for_target_torque_1000cp(self):
        rpm = rpm_for_target_torque(1000.0, target_torque=30.0)
        expected = rpm_for_target_torque(1000.0, target_torque=30.0, a_cal=A_CAL, b_cal=B_CAL)
        self.assertAlmostEqual(rpm, expected, places=3)
        self.assertGreater(rpm, 10.0)
        self.assertLess(rpm, 50.0)

    def test_eta_round_trip(self):
        eta = 5000.0
        rpm = rpm_for_target_torque(eta, target_torque=30.0)
        eta_back = eta_from_rpm_torque(rpm, 30.0, a_cal=A_CAL, b_cal=B_CAL)
        self.assertAlmostEqual(eta_back, eta, delta=eta * 0.001)

    def test_clamp_hardware_rpm(self):
        self.assertEqual(clamp_hardware_rpm(250.0), 200.0)
        self.assertEqual(clamp_hardware_rpm(0.01), 0.1)


class TestContinuousSuggestNextRpm(unittest.TestCase):
    def test_high_torque_reduces_rpm(self):
        from_85 = suggest_next_rpm_continuous(10.0, 85.0, target_torque=30.0)
        from_45 = suggest_next_rpm_continuous(10.0, 45.0, target_torque=30.0)
        self.assertLess(from_85, from_45)
        self.assertAlmostEqual(from_85, 10.0 * 30.0 / 85.0, places=4)

    def test_no_ladder_quantization(self):
        rpm_next = suggest_next_rpm_continuous(7.3, 42.0, target_torque=30.0)
        self.assertNotEqual(rpm_next, round(rpm_next))
        self.assertAlmostEqual(rpm_next, 7.3 * 30.0 / 42.0, places=4)


class FakeProbe:
    def __init__(self, torques: List[float]):
        self.torques = list(torques)
        self.calls: List[Tuple[int, float, float]] = []

    def __call__(self, cell_id: int, z_mm: float, rpm: float) -> Optional[float]:
        self.calls.append((cell_id, z_mm, rpm))
        if not self.torques:
            return None
        return self.torques.pop(0)


class TestDiscoverRpmContinuous(unittest.TestCase):
    def test_eta_guess_uses_power_law_not_snap(self):
        cfg = _default_cfg()
        eta_guess = 1000.0
        expected = round_rpm_2dp(
            initial_rpm_for_discovery(
                eta_guess,
                target_torque=cfg.target_torque,
                cold_start_rpm=cfg.cold_start_rpm,
                a_cal=cfg.a_cal,
                b_cal=cfg.b_cal,
                reference_torque=cfg.surface_torque_ref,
                rpm_min=cfg.rpm_min,
                rpm_max=cfg.rpm_max,
            )
        )
        self.assertNotAlmostEqual(expected, 5.0, places=1)
        probe = FakeProbe([30.0])
        result = discover_rpm(1, probe, config=cfg, eta_guess=eta_guess)
        if result["status"] == "uncalibrated_cell":
            self.skipTest("cell 1 not calibrated in test environment")
        self.assertEqual(result["status"], "converged")
        self.assertAlmostEqual(probe.calls[0][2], expected, places=2)
        _assert_rpm_is_2dp(self, result["rpm"])
        for probe_row in result["probes"]:
            _assert_rpm_is_2dp(self, probe_row["rpm"])


class TestDiscoverRpm(unittest.TestCase):
    def test_converged_in_window(self):
        probe = FakeProbe([30.0])
        result = discover_rpm(1, probe, config=_default_cfg())
        if result["status"] == "uncalibrated_cell":
            self.skipTest("cell 1 not calibrated in test environment")
        self.assertEqual(result["status"], "converged")
        self.assertTrue(is_discovery_success(result))
        self.assertEqual(result["rpm"], probe.calls[0][2])
        _assert_rpm_is_2dp(self, result["rpm"])

    def test_iterative_convergence(self):
        probe = FakeProbe([80.0, 32.0])
        result = discover_rpm(1, probe, config=_default_cfg())
        if result["status"] == "uncalibrated_cell":
            self.skipTest("cell 1 not calibrated")
        self.assertEqual(result["status"], "converged")
        self.assertEqual(len(result["probes"]), 2)

    def test_over_range(self):
        probe = FakeProbe([90.0])
        cfg = _default_cfg(rpm_min=0.5, rpm_max=0.5)
        result = discover_rpm(1, probe, config=cfg)
        if result["status"] == "uncalibrated_cell":
            self.skipTest("cell 1 not calibrated")
        self.assertEqual(result["status"], "over_range")

    def test_probe_failed(self):
        probe = FakeProbe([])
        result = discover_rpm(1, probe, config=_default_cfg())
        if result["status"] == "uncalibrated_cell":
            self.skipTest("cell 1 not calibrated")
        self.assertEqual(result["status"], "probe_failed")


class TestInitialRpmForDiscovery(unittest.TestCase):
    def test_cold_start_clamped(self):
        rpm = initial_rpm_for_discovery(
            None,
            target_torque=30.0,
            cold_start_rpm=5.0,
            a_cal=A_CAL,
            b_cal=B_CAL,
            reference_torque=TARGET_TORQUE_REF,
            rpm_min=0.1,
            rpm_max=200.0,
        )
        self.assertEqual(rpm, 5.0)

    def test_positive_eta_finite(self):
        rpm = initial_rpm_for_discovery(
            10000.0,
            target_torque=30.0,
            cold_start_rpm=5.0,
            a_cal=A_CAL,
            b_cal=B_CAL,
            reference_torque=TARGET_TORQUE_REF,
            rpm_min=0.1,
            rpm_max=200.0,
        )
        self.assertTrue(math.isfinite(rpm))
        self.assertGreater(rpm, 0)


class TestLoadConfig(unittest.TestCase):
    def test_loads_json(self):
        cfg = load_discovery_config()
        self.assertGreater(cfg.k_bulk, 0)
        self.assertGreater(len(cfg.valid_rpms), 0)
        self.assertGreater(cfg.a_cal, 0)
        self.assertLess(cfg.b_cal, 0)
        self.assertEqual(cfg.rpm_selection_mode, "continuous")


class TestOnProbeCallback(unittest.TestCase):
    def test_on_probe_fires_each_iteration(self):
        probe = FakeProbe([80.0, 32.0])
        seen = []

        def on_probe(_record, partial):
            seen.append({
                "status": partial.get("status"),
                "iterations": partial.get("iterations"),
            })

        result = discover_rpm(
            1,
            probe,
            config=_default_cfg(),
            on_probe=on_probe,
        )
        if result["status"] == "uncalibrated_cell":
            self.skipTest("cell 1 not calibrated")
        self.assertEqual(len(seen), len(result["probes"]))
        self.assertTrue(all(item["status"] == "probing" for item in seen))


class TestProbeExecutorMoveOnce(unittest.TestCase):
    def test_probe_executor_does_not_move(self):
        from viscometry.discovery.probe import make_probe_executor

        move_calls = []
        measure_calls = []

        def measure_fn(_client, rpm, z_mm, **kwargs):
            measure_calls.append((rpm, z_mm, kwargs))
            return [{"torque_percent": 30.0}]

        executor = make_probe_executor(
            object(),
            object(),
            measure_torque_fn=measure_fn,
        )
        torque = executor(1, -65.0, 5.0)
        self.assertEqual(torque, 30.0)
        self.assertEqual(len(measure_calls), 1)
        self.assertEqual(measure_calls[0][0], 5.0)
        self.assertEqual(measure_calls[0][1], -65.0)
        kwargs = measure_calls[0][2]
        self.assertTrue(kwargs.get("accept_overrange"))
        self.assertIn("settle_drift_threshold", kwargs)
        self.assertIn("settle_min_time_s", kwargs)
        self.assertEqual(move_calls, [])


class TestProbeExecutorDuck(unittest.TestCase):
    def test_probe_executor_passes_duck_kwarg(self):
        from viscometry.discovery.probe import make_probe_executor

        captured = {}

        def measure_fn(_client, rpm, z_mm, **kwargs):
            captured.update(kwargs)
            return [{"torque_percent": 85.0}]

        executor = make_probe_executor(
            object(),
            object(),
            measure_torque_fn=measure_fn,
            duck_torque_pct=80.0,
        )
        torque = executor(1, -65.0, 5.0)
        self.assertEqual(torque, 85.0)
        self.assertEqual(captured.get("duck_above_pct_on_first_sample"), 80.0)

    def test_probe_executor_omits_duck_when_disabled(self):
        from viscometry.discovery.probe import make_probe_executor

        captured = {}

        def measure_fn(_client, rpm, z_mm, **kwargs):
            captured.update(kwargs)
            return [{"torque_percent": 30.0}]

        executor = make_probe_executor(
            object(),
            object(),
            measure_torque_fn=measure_fn,
            duck_torque_pct=0,
        )
        executor(1, -65.0, 5.0)
        self.assertTrue(captured.get("accept_overrange"))
        self.assertNotIn("duck_above_pct_on_first_sample", captured)
        self.assertIn("settle_drift_threshold", captured)


class TestDiscoverRpmDuckStepping(unittest.TestCase):
    def test_high_first_probe_steps_down_to_convergence(self):
        probe = FakeProbe([85.0, 30.0])
        result = discover_rpm(1, probe, config=_default_cfg())
        if result["status"] == "uncalibrated_cell":
            self.skipTest("cell 1 not calibrated")
        self.assertEqual(result["status"], "converged")
        self.assertEqual(len(result["probes"]), 2)
        self.assertLess(probe.calls[1][2], probe.calls[0][2])


class TestLadderReassignment(unittest.TestCase):
    def test_closer_reading_replaces_premature_claim(self):
        from viscometry.discovery.mode import assign_ladder_reading

        converged = {}
        targets = [40.0, 45.0, 50.0]
        self.assertEqual(
            assign_ladder_reading(converged, targets, 5.0, 47.5, tolerance_pct=2.5),
            45.0,
        )
        self.assertEqual(converged[45.0], (5.0, 47.5))
        self.assertEqual(
            assign_ladder_reading(converged, targets, 34.0, 46.3, tolerance_pct=2.5),
            45.0,
        )
        self.assertEqual(converged[45.0], (34.0, 46.3))

    def test_one_rpm_cannot_own_two_targets(self):
        from viscometry.discovery.mode import assign_ladder_reading

        converged = {}
        targets = [40.0, 45.0]
        assign_ladder_reading(converged, targets, 5.0, 38.6, tolerance_pct=2.5)
        assign_ladder_reading(converged, targets, 5.0, 47.5, tolerance_pct=2.5)
        # 47.5 is closer to 45 than 38.6 is to 40, so 5 RPM moves to 45%.
        self.assertNotIn(40.0, converged)
        self.assertEqual(converged[45.0][0], 5.0)
        self.assertAlmostEqual(converged[45.0][1], 47.5)

    def test_worse_reading_does_not_replace(self):
        from viscometry.discovery.mode import assign_ladder_reading

        converged = {45.0: (34.0, 45.2)}
        targets = [45.0]
        self.assertIsNone(
            assign_ladder_reading(converged, targets, 5.0, 47.4, tolerance_pct=2.5)
        )
        self.assertEqual(converged[45.0], (34.0, 45.2))


class TestTorqueLadderMath(unittest.TestCase):
    def test_torque_window_for_target(self):
        from viscometry.discovery.torque_ladder import torque_in_target_window, torque_window_for_target

        lo, hi = torque_window_for_target(30.0)
        self.assertAlmostEqual(lo, 27.5)
        self.assertAlmostEqual(hi, 32.5)
        self.assertTrue(torque_in_target_window(30.0, 30.0))
        self.assertFalse(torque_in_target_window(26.0, 30.0))

    def test_fit_n_probe_newtonian(self):
        from viscometry.discovery.torque_ladder import fit_n_probe

        fit = fit_n_probe([1.0, 2.0, 4.0, 8.0], [10.0, 20.0, 40.0, 80.0])
        self.assertAlmostEqual(fit["n_probe"], 1.0, delta=0.05)

    def test_fit_n_probe_shear_thinning(self):
        from viscometry.discovery.torque_ladder import fit_n_probe

        rpms = [1.0, 2.0, 4.0, 8.0, 16.0]
        torques = [8.0 * (r ** 0.5) for r in rpms]
        fit = fit_n_probe(rpms, torques)
        self.assertAlmostEqual(fit["n_probe"], 0.5, delta=0.08)

    def test_is_newtonian_threshold(self):
        from viscometry.discovery.torque_ladder import is_newtonian_probe

        self.assertFalse(is_newtonian_probe(0.974))
        self.assertTrue(is_newtonian_probe(0.975))

    def test_t_top_target_branches(self):
        from viscometry.discovery.torque_ladder import t_top_target

        self.assertAlmostEqual(t_top_target(1.0), 30.0)
        self.assertAlmostEqual(t_top_target(0.5), 50.0 * (0.6 ** 0.5), places=2)

    def test_ladder_window_follows_the_descent_anchor(self):
        from viscometry.discovery.torque_ladder import ladder_window_for_n

        self.assertEqual(ladder_window_for_n(1.0), (20.0, 25.0, 30.0, 35.0, 40.0, 45.0))
        self.assertEqual(ladder_window_for_n(0.25), (35.0, 40.0, 45.0, 50.0, 55.0, 60.0))
        self.assertEqual(ladder_window_for_n(0.8)[0], 25.0)
        self.assertLessEqual(ladder_window_for_n(0.0)[-1], 75.0)

    def test_window_slides_once_then_locks(self):
        from viscometry.discovery.mode import _advance_ladder_window

        cfg = _default_cfg(
            surface_torque_ref=50.0,
            squeeze_boundary_base=0.6,
            over_range_torque_pct=85.0,
        )
        targets = [20.0, 25.0, 30.0, 35.0, 40.0, 45.0]
        # 16% at 5 RPM still clears 35% before the 200 RPM ceiling.
        k = 16.0 / (5.0 ** 0.25)
        probes = [
            {"rpm": 5.0, "torque": k * (5.0 ** 0.25)},
            {"rpm": 9.0, "torque": k * (9.0 ** 0.25)},
        ]
        targets, revisions, marked, slid = _advance_ladder_window(targets, probes, 0, None, cfg)
        self.assertTrue(slid)
        self.assertEqual(revisions, 1)
        self.assertEqual(targets, [35.0, 40.0, 45.0, 50.0, 55.0, 60.0])

        probes.append({"rpm": 20.0, "torque": k * (20.0 ** 0.25)})
        held, revisions, marked, slid = _advance_ladder_window(targets, probes, revisions, marked, cfg)
        self.assertFalse(slid)
        self.assertEqual(revisions, 1)
        self.assertEqual(held, targets)

        probes.append({"rpm": 36.0, "torque": k * (36.0 ** 0.25)})
        locked, revisions, _marked, slid = _advance_ladder_window(held, probes, revisions, marked, cfg)
        self.assertFalse(slid)
        self.assertEqual(revisions, 2)
        self.assertEqual(locked, targets)

    def test_flat_or_newtonian_history_does_not_move_the_default_window(self):
        from viscometry.discovery.mode import _advance_ladder_window

        cfg = _default_cfg(surface_torque_ref=50.0, squeeze_boundary_base=0.6, over_range_torque_pct=85.0)
        targets = [20.0, 25.0, 30.0, 35.0, 40.0, 45.0]
        flat, revisions, _marked, slid = _advance_ladder_window(
            targets,
            [{"rpm": 5.0, "torque": 11.0}, {"rpm": 20.0, "torque": 11.1}],
            0,
            None,
            cfg,
        )
        self.assertFalse(slid)
        self.assertEqual(revisions, 0)
        self.assertEqual(flat, targets)

        same, revisions, _marked, slid = _advance_ladder_window(
            targets,
            [{"rpm": 5.0, "torque": 10.0}, {"rpm": 10.0, "torque": 20.0}],
            0,
            None,
            cfg,
        )
        self.assertFalse(slid)
        self.assertEqual(revisions, 0)
        self.assertEqual(same, targets)

    def test_step_policy_stays_newtonian_until_the_speeds_span(self):
        from viscometry.discovery.torque_ladder import rpm_step_policy, suggest_rpm_for_torque_target

        early = rpm_step_policy([5.0], [11.0])
        self.assertFalse(early["trusted"])
        self.assertEqual(early["n_step"], 1.0)
        self.assertIsNone(early["max_step_ratio"])
        first = suggest_rpm_for_torque_target(
            5.0, 11.0, 20.0, early["n_step"], rpm_min=0.1, rpm_max=200.0
        )
        self.assertAlmostEqual(first, 5.0 * 20.0 / 11.0, places=4)

        narrow = rpm_step_policy([5.0, 6.0], [11.0, 12.0])
        self.assertFalse(narrow["trusted"])
        self.assertEqual(narrow["n_step"], 1.0)

    def test_two_point_shear_thinning_jump_is_capped_at_four(self):
        from viscometry.discovery.torque_ladder import rpm_step_policy, suggest_rpm_for_torque_target

        policy = rpm_step_policy([5.0, 9.0], [11.0, 12.8])
        self.assertTrue(policy["trusted"])
        self.assertAlmostEqual(policy["n_step"], 0.25, delta=0.05)
        self.assertEqual(policy["max_step_ratio"], 4.0)
        nxt = suggest_rpm_for_torque_target(
            9.0,
            12.8,
            20.0,
            policy["n_step"],
            rpm_min=0.1,
            rpm_max=200.0,
            max_step_ratio=policy["max_step_ratio"],
        )
        self.assertAlmostEqual(nxt, 36.0, places=2)
        self.assertLess(nxt, 9.0 * (20.0 / 12.8) ** (1.0 / 0.25))

    def test_three_point_fit_may_jump_further_and_a_poor_fit_may_not(self):
        from viscometry.discovery.torque_ladder import rpm_step_policy

        rpms = [5.0, 15.0, 45.0]
        torques = [11.0 * ((rpm / 5.0) ** 0.25) for rpm in rpms]
        confident = rpm_step_policy(rpms, torques)
        self.assertEqual(confident["fit_method"], "power_law")
        self.assertEqual(confident["max_step_ratio"], 8.0)
        self.assertAlmostEqual(confident["n_step"], 0.25, delta=0.03)

        poor = rpm_step_policy([5.0, 12.0, 40.0], [11.0, 18.0, 12.0])
        self.assertLess(poor["r_squared"], 0.8)
        self.assertEqual(poor["max_step_ratio"], 4.0)

    def test_flat_wide_span_takes_a_capped_exploratory_step(self):
        from viscometry.discovery.torque_ladder import rpm_step_policy, suggest_rpm_for_torque_target

        policy = rpm_step_policy([5.0, 20.0], [11.0, 11.2])
        self.assertEqual(policy["fit_method"], "exploratory_flat")
        self.assertEqual(policy["n_step"], 0.15)
        self.assertEqual(policy["max_step_ratio"], 4.0)
        nxt = suggest_rpm_for_torque_target(
            20.0,
            11.2,
            20.0,
            0.0,
            rpm_min=0.1,
            rpm_max=200.0,
        )
        self.assertAlmostEqual(nxt, 80.0, places=2)

    def test_downward_step_is_capped_too(self):
        from viscometry.discovery.torque_ladder import suggest_rpm_for_torque_target

        nxt = suggest_rpm_for_torque_target(
            10.0,
            40.0,
            20.0,
            0.25,
            rpm_min=0.1,
            rpm_max=200.0,
            max_step_ratio=4.0,
        )
        self.assertAlmostEqual(nxt, 2.5, places=4)


class TestDiscoveryLanding(unittest.TestCase):
    def _mock_cell_data(self, hit_z: float, torque: float, rpm: float = 5.0):
        return {
            -65.0: {rpm: [{"torque_percent": 25.0}], "_metrics": {rpm: {"Hit_Detected": False}}},
            hit_z: {rpm: [{"torque_percent": torque}], "_metrics": {rpm: {"Hit_Detected": False}}},
            hit_z - 0.02: {
                rpm: [{"torque_percent": 60.0}],
                "_metrics": {rpm: {"Hit_Detected": True}},
            },
            hit_z - 0.04: {
                rpm: [{"torque_percent": 61.0}],
                "_metrics": {rpm: {"Hit_Detected": True}},
            },
            hit_z - 0.06: {
                rpm: [{"torque_percent": 62.0}],
                "_metrics": {rpm: {"Hit_Detected": True}},
            },
        }

    def test_extract_t_bottom_hit_detected(self):
        from viscometry.discovery.landing import extract_t_bottom

        data = self._mock_cell_data(-65.22, 48.0)
        out = extract_t_bottom(data, 5.0, "hit_detected")
        self.assertAlmostEqual(out["t_bottom"], 48.0)
        self.assertAlmostEqual(out["z_bottom_mm"], -65.22)

    def test_extract_t_bottom_fail_safe_na(self):
        from viscometry.discovery.landing import extract_t_bottom

        data = self._mock_cell_data(-65.22, 48.0)
        out = extract_t_bottom(data, 5.0, "fail_safe")
        self.assertIsNone(out["t_bottom"])

    def test_landing_ok_boundaries(self):
        from viscometry.discovery.landing import compute_landing_metrics

        ok = compute_landing_metrics(30.0, 50.0, "hit_detected")
        self.assertTrue(ok["landing_ok"])
        self.assertEqual(ok["landing_status"], "ok")
        high = compute_landing_metrics(30.0, 60.0, "hit_detected")
        self.assertEqual(high["landing_status"], "high")
        low = compute_landing_metrics(30.0, 40.0, "hit_detected")
        self.assertEqual(low["landing_status"], "low")
        na = compute_landing_metrics(30.0, 50.0, "manual_terminate")
        self.assertEqual(na["landing_status"], "na")


class TestDiscoverRpmStage2(unittest.TestCase):
    def test_stage2_newtonian_converges(self):
        from viscometry.discovery.mode import discover_rpm_stage2

        probe = PowerLawFakeProbe(k=6.0, n=1.0)
        cfg = _default_cfg(
            discovery_stage2_enabled=True,
            ladder_max_iterations_per_target=5,
            hello_probe_rpm=5.0,
        )
        result = discover_rpm_stage2(1, probe, config=cfg)
        if result["status"] == "uncalibrated_cell":
            self.skipTest("cell 1 not calibrated")
        self.assertEqual(result["status"], "converged")
        self.assertEqual(
            [float(t) for t in result.get("ladder_targets") or []],
            [20.0, 25.0, 30.0, 35.0, 40.0, 45.0],
        )
        self.assertTrue(result.get("is_newtonian"))
        self.assertEqual(result.get("discovery_path"), "newtonian")
        self.assertIsNotNone(result.get("rpm_30"))
        self.assertIsNotNone(result.get("n_probe"))

    def test_hello_retries_when_first_probe_exceeds_ceiling(self):
        from unittest.mock import patch
        from viscometry.discovery.mode import discover_rpm_stage2

        class _Probe:
            def __init__(self):
                self.calls = []

            def __call__(self, cell_id, z_mm, rpm):
                self.calls.append(float(rpm))
                if abs(rpm - 5.0) < 1e-6:
                    return 110.0
                if abs(rpm - 1.0) < 1e-6:
                    return 40.0
                return 30.0

        probe = _Probe()
        cfg = _default_cfg(
            discovery_stage2_enabled=True,
            hello_probe_rpm=5.0,
            rpm_min=0.1,
            over_range_torque_pct=85.0,
            ladder_max_iterations_per_target=2,
        )
        with patch("viscometry.discovery.mode.get_bulk_probe_z", return_value=-65.0):
            result = discover_rpm_stage2(1, probe, config=cfg)
        self.assertEqual(probe.calls[0], 5.0)
        self.assertEqual(probe.calls[1], 1.0)
        self.assertNotEqual(probe.calls[2], 0.1)
        self.assertNotEqual(result.get("status"), "ladder_over_range")

    def test_hello_retries_down_to_floor_when_one_rpm_still_high(self):
        from unittest.mock import patch
        from viscometry.discovery.mode import discover_rpm_stage2

        class _Probe:
            def __init__(self):
                self.calls = []

            def __call__(self, cell_id, z_mm, rpm):
                self.calls.append(float(rpm))
                if abs(rpm - 5.0) < 1e-6:
                    return 95.0
                if abs(rpm - 1.0) < 1e-6:
                    return 90.0
                return 40.0

        probe = _Probe()
        cfg = _default_cfg(
            discovery_stage2_enabled=True,
            hello_probe_rpm=5.0,
            rpm_min=0.1,
            over_range_torque_pct=85.0,
            ladder_max_iterations_per_target=2,
        )
        with patch("viscometry.discovery.mode.get_bulk_probe_z", return_value=-65.0):
            result = discover_rpm_stage2(1, probe, config=cfg)
        self.assertEqual(probe.calls[:3], [5.0, 1.0, 0.1])
        self.assertGreater(len(probe.calls), 3)
        self.assertNotEqual(result.get("status"), "probe_failed")

    def test_hello_over_range_skips_cell_after_floor(self):
        from unittest.mock import patch
        from viscometry.discovery.mode import discover_rpm_stage2

        class _Probe:
            def __init__(self):
                self.calls = []

            def __call__(self, cell_id, z_mm, rpm):
                self.calls.append(float(rpm))
                return 120.0

        probe = _Probe()
        cfg = _default_cfg(
            discovery_stage2_enabled=True,
            hello_probe_rpm=5.0,
            rpm_min=0.1,
            over_range_torque_pct=85.0,
        )
        with patch("viscometry.discovery.mode.get_bulk_probe_z", return_value=-65.0):
            result = discover_rpm_stage2(1, probe, config=cfg)
        self.assertEqual(probe.calls, [5.0, 1.0, 0.1])
        self.assertEqual(result.get("status"), "ladder_over_range")
        self.assertIsNone(result.get("rpm"))

    def test_in_range_hello_is_the_first_ladder_point(self):
        from unittest.mock import patch
        from viscometry.discovery.mode import discover_rpm_stage2

        class _Probe:
            def __init__(self):
                self.calls = []

            def __call__(self, cell_id, z_mm, rpm):
                self.calls.append(float(rpm))
                return min(40.0, 12.0 * (float(rpm) / 5.0))

        probe = _Probe()
        cfg = _default_cfg(
            discovery_stage2_enabled=True,
            hello_probe_rpm=5.0,
            rpm_min=0.1,
            rpm_max=200.0,
            ladder_max_iterations_per_target=6,
        )
        with patch("viscometry.discovery.mode.get_bulk_probe_z", return_value=-65.0):
            result = discover_rpm_stage2(1, probe, config=cfg, max_screening_rpms=6)
        self.assertEqual(probe.calls.count(5.0), 1)
        self.assertTrue(result.get("screening_rpms"))
        self.assertNotIn(result.get("status"), ("ladder_failed", "ladder_over_range"))

    def test_first_ladder_step_stays_newtonian(self):
        from unittest.mock import patch
        from viscometry.discovery.mode import discover_rpm_stage2

        probe = PowerLawFakeProbe(k=3.0, n=1.0)
        cfg = _default_cfg(
            discovery_stage2_enabled=True,
            hello_probe_rpm=5.0,
            ladder_max_iterations_per_target=5,
        )
        with patch("viscometry.discovery.mode.get_bulk_probe_z", return_value=-65.0):
            discover_rpm_stage2(1, probe, config=cfg)
        self.assertEqual(probe.calls[0][2], 5.0)
        self.assertAlmostEqual(probe.calls[1][2], 5.0 * 20.0 / 15.0, delta=0.02)

    def test_strong_shear_thinning_jumps_to_the_first_window(self):
        from unittest.mock import patch
        from viscometry.discovery.mode import discover_rpm_stage2

        probe = PowerLawFakeProbe(k=11.0 / (5.0 ** 0.25), n=0.25)
        cfg = _default_cfg(
            discovery_stage2_enabled=True,
            hello_probe_rpm=5.0,
            ladder_max_iterations_per_target=5,
            min_power_law_r_squared=0.5,
        )
        with patch("viscometry.discovery.mode.get_bulk_probe_z", return_value=-65.0):
            result = discover_rpm_stage2(1, probe, config=cfg, max_screening_rpms=6)
        self.assertNotIn(
            result.get("status"),
            ("ladder_failed", "ladder_window_unreachable", "probe_failed"),
        )
        self.assertEqual(
            [float(t) for t in result.get("ladder_targets") or []],
            [20.0, 25.0, 30.0, 35.0, 40.0, 45.0],
        )
        self.assertIsNotNone(result.get("rpm_20"))
        self.assertGreaterEqual(len(probe.calls), 3)
        self.assertGreater(probe.calls[2][2], probe.calls[1][2] * 2.5)
        self.assertLessEqual(probe.calls[2][2], probe.calls[1][2] * 4.0 + 0.05)

    def test_reachable_shear_thinning_slides_the_window(self):
        from unittest.mock import patch
        from viscometry.discovery.mode import discover_rpm_stage2

        probe = PowerLawFakeProbe(k=16.0 / (5.0 ** 0.25), n=0.25)
        cfg = _default_cfg(
            discovery_stage2_enabled=True,
            hello_probe_rpm=5.0,
            ladder_max_iterations_per_target=6,
            min_power_law_r_squared=0.5,
        )
        with patch("viscometry.discovery.mode.get_bulk_probe_z", return_value=-65.0):
            result = discover_rpm_stage2(1, probe, config=cfg, max_screening_rpms=6)
        self.assertNotIn(
            result.get("status"),
            ("ladder_failed", "ladder_window_unreachable", "probe_failed"),
        )
        self.assertEqual(
            [float(t) for t in result.get("ladder_targets") or []],
            [35.0, 40.0, 45.0, 50.0, 55.0, 60.0],
        )
        self.assertTrue(result.get("ladder_window_fixed"))
        self.assertIsNotNone(result.get("rpm_35"))


class TestSampleWindowStop(unittest.TestCase):
    def test_noisy_in_range_discovery_probe_does_not_stop_until_stable(self):
        from viscometry.discovery.probe import sample_window_should_stop

        self.assertFalse(
            sample_window_should_stop(
                [8.0, 12.0, 9.0],
                window_size=3,
                cv_threshold=0.005,
                duck_ceiling_pct=80.0,
            )
        )
        self.assertTrue(
            sample_window_should_stop(
                [10.0, 10.01, 9.99],
                window_size=3,
                cv_threshold=0.005,
                duck_ceiling_pct=80.0,
            )
        )

    def test_noisy_z_scan_keeps_the_cv_gate(self):
        from viscometry.discovery.probe import sample_window_should_stop

        self.assertFalse(
            sample_window_should_stop(
                [8.0, 12.0, 9.0],
                window_size=3,
                cv_threshold=0.005,
            )
        )

    def test_stable_window_stops_without_a_discovery_ceiling(self):
        from viscometry.discovery.probe import sample_window_should_stop

        self.assertTrue(
            sample_window_should_stop(
                [30.0, 30.01, 29.99],
                window_size=3,
                cv_threshold=0.005,
            )
        )

    def test_discovery_probe_over_ceiling_does_not_take_the_shortcut(self):
        from viscometry.discovery.probe import sample_window_should_stop

        self.assertFalse(
            sample_window_should_stop(
                [90.0, 95.0, 88.0],
                window_size=3,
                cv_threshold=0.005,
                duck_ceiling_pct=80.0,
            )
        )

    def test_slow_drift_blocks_exit_even_when_cv_is_low(self):
        from viscometry.discovery.probe import sample_window_should_stop

        # Nearly linear slow drift: low point-to-point noise, clear trend.
        drifting = [40.0, 40.4, 40.8]
        self.assertTrue(
            sample_window_should_stop(
                drifting,
                window_size=3,
                cv_threshold=0.02,
            )
        )
        self.assertFalse(
            sample_window_should_stop(
                drifting,
                window_size=3,
                cv_threshold=0.02,
                drift_threshold=0.01,
            )
        )

    def test_settled_torque_uses_trailing_window(self):
        from viscometry.discovery.probe import (
            mean_torque_from_measurements,
            settled_torque_from_measurements,
        )

        rows = [
            {"torque_percent": 50.0},
            {"torque_percent": 48.0},
            {"torque_percent": 40.0},
            {"torque_percent": 40.1},
            {"torque_percent": 39.9},
        ]
        self.assertAlmostEqual(mean_torque_from_measurements(rows), 43.6, places=5)
        self.assertAlmostEqual(
            settled_torque_from_measurements(rows, window_size=3),
            40.0,
            places=5,
        )

    def test_stage2_shear_thinning_path(self):
        from viscometry.discovery.mode import discover_rpm_stage2

        probe = PowerLawFakeProbe(k=12.0, n=0.5)
        cfg = _default_cfg(
            discovery_stage2_enabled=True,
            ladder_max_iterations_per_target=6,
            hello_probe_rpm=2.0,
            min_power_law_r_squared=0.5,
        )
        result = discover_rpm_stage2(1, probe, config=cfg)
        if result["status"] == "uncalibrated_cell":
            self.skipTest("cell 1 not calibrated")
        self.assertEqual(result["status"], "converged")
        self.assertFalse(result.get("is_newtonian"))
        self.assertEqual(result.get("discovery_path"), "non_newtonian")
        self.assertGreater(result.get("T_top_target", 0), 30.0)

    def test_discovery_payload_stage2_fields(self):
        from viscometry.discovery.runner import discovery_result_to_web_payload

        payload = discovery_result_to_web_payload(
            3,
            {
                "rpm": 4.5,
                "status": "converged",
                "probes": [],
                "n_probe": 0.52,
                "T_top": 38.0,
                "T_bottom": 50.0,
                "S": 1.32,
                "landing_status": "ok",
            },
        )
        self.assertEqual(payload["n_probe"], 0.52)
        self.assertEqual(payload["T_top"], 38.0)
        self.assertEqual(payload["landing_status"], "ok")


class TestWebDiscoverySafety(unittest.TestCase):
    def test_regular_run_clear_payload_disables_discovery(self):
        from viscometry.web.app import ViscometryWebInterface

        payload = ViscometryWebInterface._regular_run_mode_clear_payload()
        self.assertFalse(payload.get("discovery_mode_enabled"))

    def test_runtime_discovery_defaults(self):
        from viscometry.web.app import ViscometryWebInterface

        iface = ViscometryWebInterface()
        settings = iface.get_runtime_settings()
        self.assertEqual(settings.get("discovery_probe_duration_s"), 60.0)
        self.assertEqual(settings.get("discovery_duck_torque_pct"), 80.0)
        self.assertEqual(settings.get("discovery_handoff_pause_s"), 10.0)
        self.assertTrue(settings.get("discovery_proceed_with_run"))

    def test_proceed_with_run_round_trip(self):
        from viscometry.web.app import ViscometryWebInterface

        iface = ViscometryWebInterface()
        self.assertTrue(iface.get_runtime_settings().get("discovery_proceed_with_run"))
        disabled = iface.update_runtime_settings({"discovery_proceed_with_run": False})
        self.assertFalse(disabled.get("discovery_proceed_with_run"))
        enabled = iface.update_runtime_settings({"discovery_proceed_with_run": True})
        self.assertTrue(enabled.get("discovery_proceed_with_run"))


class TestScreeningSelection(unittest.TestCase):
    def _rungs(self, pairs):
        return [
            {"target_pct": torque, "rpm": rpm, "torque": torque, "status": "on_target"}
            for rpm, torque in pairs
        ]

    def test_cap_1_from_multiple_rungs_returns_single_midspan_speed(self):
        from viscometry.discovery.torque_ladder import select_screening_rpms

        rungs = self._rungs([
            (1.0, 20.0),
            (1.6, 25.0),
            (2.5, 30.0),
            (4.0, 35.0),
            (6.3, 40.0),
            (10.0, 45.0),
        ])
        chosen = select_screening_rpms(rungs, max_rpms=1)
        self.assertEqual(len(chosen), 1)
        # Geometric midpoint of [1, 10] is ~3.16; nearest landed is 2.5 or 4.0.
        self.assertIn(chosen[0], (2.5, 4.0))

    def test_cap_1_from_single_rung(self):
        from viscometry.discovery.torque_ladder import select_screening_rpms

        chosen = select_screening_rpms(self._rungs([(7.3, 30.0)]), max_rpms=1)
        self.assertEqual(chosen, [7.3])

    def test_pick_logspaced_count_one_avoids_divide_by_zero(self):
        from viscometry.discovery.torque_ladder import _pick_logspaced

        self.assertEqual(_pick_logspaced([], 1), [])
        self.assertEqual(_pick_logspaced([5.0], 1), [5.0])
        # Equal log distance to mid → lower RPM wins on the secondary key.
        self.assertEqual(_pick_logspaced([1.0, 10.0], 1), [1.0])
        mid = _pick_logspaced([1.0, 2.5, 4.0, 10.0], 1)
        self.assertEqual(len(mid), 1)
        self.assertIn(mid[0], (2.5, 4.0))

    def test_cap_4_from_six_keeps_the_ends(self):
        from viscometry.discovery.torque_ladder import select_screening_rpms

        rungs = self._rungs([
            (1.0, 20.0),
            (1.6, 25.0),
            (2.5, 30.0),
            (4.0, 35.0),
            (6.3, 40.0),
            (10.0, 45.0),
        ])
        chosen = select_screening_rpms(rungs, max_rpms=4)
        self.assertEqual(len(chosen), 4)
        self.assertEqual(chosen[0], 1.0)
        self.assertEqual(chosen[-1], 10.0)
        self.assertEqual(chosen, sorted(chosen))

    def test_cap_10_fills_logspaced_without_new_probes(self):
        from viscometry.discovery.torque_ladder import select_screening_rpms

        rungs = self._rungs([
            (2.0, 20.0),
            (2.5, 25.0),
            (3.0, 30.0),
            (3.5, 35.0),
            (4.0, 40.0),
            (4.5, 45.0),
        ])
        chosen = select_screening_rpms(rungs, max_rpms=10)
        self.assertGreater(len(chosen), 6)
        self.assertLessEqual(len(chosen), 10)
        self.assertEqual(chosen[0], 2.0)
        self.assertEqual(chosen[-1], 4.5)
        for rpm in chosen:
            self.assertGreaterEqual(rpm, 2.0)
            self.assertLessEqual(rpm, 4.5)

    def test_incomplete_ladder_snaps_instead_of_clumping(self):
        from viscometry.discovery.torque_ladder import select_screening_rpms

        rungs = [
            {"target_pct": 35.0, "rpm": 71.23, "torque": 37.2, "status": "on_target"},
            {"target_pct": 40.0, "rpm": 113.16, "torque": 41.8, "status": "on_target"},
            {"target_pct": 45.0, "rpm": 200.0, "torque": 46.9, "status": "on_target"},
            {"target_pct": 50.0, "rpm": 173.5, "torque": 49.0, "status": "on_target"},
            {"target_pct": 55.0, "rpm": None, "torque": None, "status": "out_of_range"},
            {"target_pct": 60.0, "rpm": None, "torque": None, "status": "out_of_range"},
        ]
        chosen = select_screening_rpms(rungs, max_rpms=6, torque_lo=35.0, torque_hi=60.0)
        self.assertEqual(chosen[0], 71.23)
        self.assertEqual(chosen[-1], 200.0)
        self.assertEqual(len(chosen), 6)
        self.assertIn(113.16, chosen)
        self.assertNotIn(107.65, chosen)
        # No pair closer than ~15% after snap-to-landed.
        for left, right in zip(chosen, chosen[1:]):
            self.assertGreaterEqual(right / left, 1.12)

    def test_two_point_ladder_fills_geometrically(self):
        from viscometry.discovery.torque_ladder import select_screening_rpms

        chosen = select_screening_rpms(
            self._rungs([(71.23, 37.2), (200.0, 46.9)]),
            max_rpms=6,
            torque_lo=35.0,
            torque_hi=60.0,
        )
        self.assertEqual(chosen[0], 71.23)
        self.assertEqual(chosen[-1], 200.0)
        self.assertEqual(len(chosen), 6)
        self.assertEqual(chosen, sorted(chosen))

    def test_flat_or_inverted_ladder_still_fills(self):
        from viscometry.discovery.torque_ladder import select_screening_rpms

        flat = select_screening_rpms(
            self._rungs([(71.23, 40.0), (200.0, 40.5)]),
            max_rpms=6,
            torque_lo=35.0,
            torque_hi=60.0,
        )
        self.assertEqual(len(flat), 6)
        self.assertEqual(flat[0], 71.23)
        self.assertEqual(flat[-1], 200.0)

        inverted = select_screening_rpms(
            self._rungs([(71.23, 49.0), (200.0, 46.9)]),
            max_rpms=6,
            torque_lo=35.0,
            torque_hi=60.0,
        )
        self.assertEqual(len(inverted), 6)
        self.assertEqual(inverted[0], 71.23)
        self.assertEqual(inverted[-1], 200.0)

    def test_tiny_span_returns_landed_only(self):
        from viscometry.discovery.torque_ladder import select_screening_rpms

        chosen = select_screening_rpms(
            self._rungs([(100.0, 40.0), (105.0, 42.0), (110.0, 44.0)]),
            max_rpms=6,
            torque_lo=35.0,
            torque_hi=60.0,
        )
        self.assertEqual(chosen, [100.0, 105.0, 110.0])

    def test_zero_rungs_returns_nothing(self):
        from viscometry.discovery.torque_ladder import select_screening_rpms

        self.assertEqual(select_screening_rpms([], max_rpms=6), [])
        missed = [{"target_pct": 20.0, "rpm": None, "torque": None, "status": "pending"}]
        self.assertEqual(select_screening_rpms(missed, max_rpms=6), [])

    def test_missing_calibration_skips(self):
        from unittest.mock import patch
        from viscometry.discovery.mode import discover_rpm_stage2, get_bulk_probe_z

        self.assertIsNone(get_bulk_probe_z(99999))
        probe = PowerLawFakeProbe(k=6.0, n=1.0)
        cfg = _default_cfg(discovery_stage2_enabled=True)
        with patch("viscometry.discovery.mode.get_bulk_probe_z", return_value=None):
            result = discover_rpm_stage2(99999, probe, config=cfg, max_screening_rpms=6)
        self.assertEqual(result.get("status"), "uncalibrated_cell")
        self.assertEqual(probe.calls, [])
        self.assertFalse(result.get("screening_rpms"))


class TestReachableTorqueWindow(unittest.TestCase):
    def _cfg(self, **overrides):
        base = dict(
            discovery_stage2_enabled=True,
            ladder_max_iterations_per_target=6,
            hello_probe_rpm=5.0,
            rpm_min=0.1,
            rpm_max=200.0,
        )
        base.update(overrides)
        return _default_cfg(**base)

    def test_thin_sample_stops_at_max_rpm_and_includes_it(self):
        from unittest.mock import patch
        from viscometry.discovery.mode import discover_rpm_stage2

        class _Probe:
            def __init__(self):
                self.calls = []

            def __call__(self, cell_id, z_mm, rpm):
                self.calls.append(float(rpm))
                return min(34.0, 20.0 * (float(rpm) / 86.0))

        probe = _Probe()
        with patch("viscometry.discovery.mode.get_bulk_probe_z", return_value=-65.0):
            result = discover_rpm_stage2(1, probe, config=self._cfg(), max_screening_rpms=6)
        speeds = result.get("screening_rpms") or []
        self.assertTrue(speeds)
        self.assertAlmostEqual(speeds[0], min(speeds), places=2)
        self.assertAlmostEqual(speeds[-1], 200.0, places=2)
        self.assertLessEqual(probe.calls.count(200.0), 2)
        self.assertEqual(result.get("status"), "converged")

    def test_max_rpm_edge_does_not_duplicate_converged_target_row(self):
        """Ceiling probe near an existing target must not invent a second row.

        Reproduces Cell 16: 40% already claimed at ~199 RPM / 40.1%, then a
        200 RPM ceiling reading at 40.3% while chasing 45%.
        """
        from unittest.mock import patch
        from viscometry.discovery.mode import discover_rpm_stage2

        class _Probe:
            def __init__(self):
                self.calls = []

            def __call__(self, cell_id, z_mm, rpm):
                r = float(rpm)
                self.calls.append(r)
                # Roughly matches the live ladder: 20–40% land, 45% needs >200.
                return 20.0 * (r / 100.0) ** 0.95

        probe = _Probe()
        with patch("viscometry.discovery.mode.get_bulk_probe_z", return_value=-65.0):
            result = discover_rpm_stage2(1, probe, config=self._cfg(), max_screening_rpms=6)

        rungs = result.get("screening_rungs") or []
        target_counts = {}
        for row in rungs:
            key = round(float(row.get("target_pct")), 0)
            target_counts[key] = target_counts.get(key, 0) + 1
        self.assertEqual(target_counts.get(40.0, 0), 1, rungs)
        self.assertLessEqual(target_counts.get(40.3, 0), 0, rungs)

        forty = next(row for row in rungs if abs(float(row["target_pct"]) - 40.0) < 1e-6)
        self.assertEqual(forty["status"], "on_target")
        self.assertIsNotNone(forty.get("rpm"))

        speeds = result.get("screening_rpms") or []
        self.assertTrue(speeds)
        self.assertAlmostEqual(speeds[-1], 200.0, places=2)
        self.assertEqual(result.get("status"), "converged")

    def test_thick_sample_skips_unreachable_low_targets(self):
        from unittest.mock import patch
        from viscometry.discovery.mode import discover_rpm_stage2

        class _Probe:
            def __init__(self):
                self.calls = []

            def __call__(self, cell_id, z_mm, rpm):
                self.calls.append(float(rpm))
                rpm = float(rpm)
                if rpm <= 0.12:
                    return 30.0
                return 30.0 * (rpm / 0.1)

        probe = _Probe()
        with patch("viscometry.discovery.mode.get_bulk_probe_z", return_value=-65.0):
            result = discover_rpm_stage2(1, probe, config=self._cfg(), max_screening_rpms=6)
        speeds = result.get("screening_rpms") or []
        self.assertTrue(speeds)
        self.assertAlmostEqual(min(speeds), 0.1, places=2)
        self.assertEqual(result.get("status"), "converged")
        floor_probes = sum(1 for rpm in probe.calls if abs(rpm - 0.1) < 0.02)
        self.assertLessEqual(floor_probes, 8)

    def test_below_window_at_max_rpm_takes_thin_sample_route(self):
        from unittest.mock import patch
        from viscometry.discovery.mode import discover_rpm_stage2

        class _Probe:
            def __call__(self, cell_id, z_mm, rpm):
                return 10.0

        with patch("viscometry.discovery.mode.get_bulk_probe_z", return_value=-65.0):
            result = discover_rpm_stage2(1, _Probe(), config=self._cfg(), max_screening_rpms=6)
        self.assertEqual(result.get("status"), "converged")
        self.assertEqual(result.get("discovery_route"), "thin_sample")
        self.assertEqual(result.get("screening_rpms"), [150.0, 160.0, 170.0, 180.0, 190.0, 200.0])

    def test_thin_sample_route_disabled_keeps_window_failure(self):
        from unittest.mock import patch
        from viscometry.discovery.mode import discover_rpm_stage2

        class _Probe:
            def __call__(self, cell_id, z_mm, rpm):
                return 10.0

        cfg = self._cfg(thin_sample_enabled=False)
        with patch("viscometry.discovery.mode.get_bulk_probe_z", return_value=-65.0):
            result = discover_rpm_stage2(1, _Probe(), config=cfg, max_screening_rpms=6)
        self.assertEqual(result.get("status"), "ladder_window_unreachable")
        self.assertFalse(result.get("screening_rpms"))
        self.assertIn("20%", result.get("ladder_failure_reason") or "")

    def test_above_window_at_min_rpm_returns_no_speeds(self):
        from unittest.mock import patch
        from viscometry.discovery.mode import discover_rpm_stage2

        class _Probe:
            def __call__(self, cell_id, z_mm, rpm):
                return 60.0

        with patch("viscometry.discovery.mode.get_bulk_probe_z", return_value=-65.0):
            result = discover_rpm_stage2(1, _Probe(), config=self._cfg(), max_screening_rpms=6)
        self.assertEqual(result.get("status"), "ladder_window_unreachable")
        self.assertFalse(result.get("screening_rpms"))
        self.assertIn("45%", result.get("ladder_failure_reason") or "")

    def test_high_viscosity_skips_lower_targets_and_autofills_matching_slot(self):
        from unittest.mock import patch
        from viscometry.discovery.mode import discover_rpm_stage2

        class _HighViscProbe:
            def __init__(self):
                self.calls = []

            def __call__(self, cell_id, z_mm, rpm):
                r = float(rpm)
                self.calls.append(r)
                if r >= 1.0:
                    return 95.0  # over-range hello
                # Between 0.1 and 0.15, torque goes from 30% to 45%
                return 30.0 + (r - 0.1) * (15.0 / 0.05)

        probe = _HighViscProbe()
        cfg = self._cfg(
            discovery_stage2_enabled=True,
            hello_probe_rpm=5.0,
            rpm_min=0.1,
            rpm_max=200.0,
            ladder_max_iterations_per_target=6,
        )
        with patch("viscometry.discovery.mode.get_bulk_probe_z", return_value=-65.0):
            result = discover_rpm_stage2(1, probe, config=cfg, max_screening_rpms=6)

        self.assertEqual(result.get("status"), "converged")
        self.assertEqual(result.get("rpm_30"), 0.1)
        self.assertAlmostEqual(result.get("torque_30"), 30.0, places=1)
        self.assertIsNone(result.get("rpm_20"))
        self.assertIsNone(result.get("rpm_25"))

        rungs = {r["target_pct"]: r for r in result.get("screening_rungs", [])}
        self.assertEqual(rungs[20.0]["status"], "out_of_range")
        self.assertEqual(rungs[25.0]["status"], "out_of_range")
        self.assertEqual(rungs[30.0]["status"], "on_target")
        self.assertEqual(rungs[30.0]["rpm"], 0.1)

        speeds = result.get("screening_rpms", [])
        self.assertEqual(len(speeds), 6)
        self.assertAlmostEqual(speeds[0], 0.10, places=2)
        self.assertAlmostEqual(speeds[-1], 0.15, places=2)


class _LinearProbe:
    """Torque = slope * rpm, with optional per-call overrides."""

    def __init__(self, slope, overrides=None):
        self.slope = float(slope)
        self.calls = []
        self.overrides = dict(overrides or {})
        self.low_signal_calls = []

    def set_low_signal_mode(self, enabled):
        self.low_signal_calls.append(bool(enabled))

    def __call__(self, cell_id, z_mm, rpm):
        self.calls.append(round(float(rpm), 2))
        rpm_key = round(float(rpm), 2)
        queue = self.overrides.get(rpm_key)
        if queue:
            return queue.pop(0)
        return self.slope * float(rpm)


class TestThinSampleRoute(unittest.TestCase):
    def _cfg(self, **overrides):
        base = dict(
            discovery_stage2_enabled=True,
            ladder_max_iterations_per_target=6,
            hello_probe_rpm=5.0,
            rpm_min=0.1,
            rpm_max=200.0,
        )
        base.update(overrides)
        return _default_cfg(**base)

    def _run(self, probe, *, count=6, **cfg_overrides):
        from unittest.mock import patch
        from viscometry.discovery.mode import discover_rpm_stage2

        with patch("viscometry.discovery.mode.get_bulk_probe_z", return_value=-65.0):
            return discover_rpm_stage2(
                1, probe, config=self._cfg(**cfg_overrides), max_screening_rpms=count
            )

    def test_only_first_rung_at_max_rpm_uses_ten_rpm_steps(self):
        for count, expected in (
            (4, [170.0, 180.0, 190.0, 200.0]),
            (6, [150.0, 160.0, 170.0, 180.0, 190.0, 200.0]),
            (8, [130.0, 140.0, 150.0, 160.0, 170.0, 180.0, 190.0, 200.0]),
        ):
            with self.subTest(count=count):
                result = self._run(_LinearProbe(0.1), count=count)  # 200 RPM -> 20%
                self.assertEqual(result.get("status"), "converged")
                self.assertEqual(result.get("discovery_route"), "thin_sample")
                self.assertEqual(result.get("screening_rpms"), expected)
                self.assertEqual(result.get("rpm"), expected[0])
                self.assertEqual(result.get("ladder_status"), "partial")
                self.assertAlmostEqual(result.get("torque_floor_pct"), 1.0)

    def test_floor_limits_the_walk(self):
        result = self._run(_LinearProbe(0.006))  # 200 -> 1.2%, 160 -> 0.96%
        self.assertEqual(result.get("status"), "converged")
        self.assertEqual(result.get("screening_rpms"), [170.0, 180.0, 190.0, 200.0])

    def test_below_floor_at_max_rpm_is_under_range(self):
        result = self._run(_LinearProbe(0.004))  # 200 -> 0.8%
        self.assertEqual(result.get("status"), "ladder_under_range")
        self.assertFalse(result.get("screening_rpms"))
        self.assertIn("1%", result.get("ladder_failure_reason") or "")

    def test_single_speed_cap_returns_max_rpm_only(self):
        result = self._run(_LinearProbe(0.05), count=1)
        self.assertEqual(result.get("screening_rpms"), [200.0])

    def test_sub_floor_reading_is_confirmed_before_walk_stops(self):
        # One spurious low reading at 170 RPM must not truncate the speed list.
        probe = _LinearProbe(0.02, overrides={170.0: [0.4]})
        result = self._run(probe)
        self.assertEqual(
            result.get("screening_rpms"), [150.0, 160.0, 170.0, 180.0, 190.0, 200.0]
        )
        self.assertEqual(probe.calls.count(170.0), 2)

    def test_confirmed_sub_floor_reading_stops_the_walk(self):
        probe = _LinearProbe(0.02, overrides={170.0: [0.4, 0.5]})
        result = self._run(probe)
        self.assertEqual(result.get("screening_rpms"), [180.0, 190.0, 200.0])
        self.assertNotIn(160.0, probe.calls)

    def test_low_signal_mode_is_scoped_to_the_route(self):
        probe = _LinearProbe(0.1)
        self._run(probe)
        self.assertEqual(probe.low_signal_calls, [True, False])

    def test_plain_probe_without_low_signal_hook_still_works(self):
        class _Plain:
            def __call__(self, cell_id, z_mm, rpm):
                return 0.1 * float(rpm)

        result = self._run(_Plain())
        self.assertEqual(result.get("status"), "converged")

    def test_thin_rungs_are_labelled_low_torque(self):
        result = self._run(_LinearProbe(0.03))  # 200 -> 6%
        statuses = {r["status"] for r in result.get("screening_rungs", [])}
        self.assertIn("low_torque", statuses)
        low = [r for r in result["screening_rungs"] if r["status"] == "low_torque"]
        self.assertEqual(sorted(r["rpm"] for r in low), result["screening_rpms"])

    def test_ladder_still_used_when_max_rpm_reaches_above_first_rung(self):
        result = self._run(_LinearProbe(0.15))  # 200 -> 30%
        self.assertNotEqual(result.get("discovery_route"), "thin_sample")


class TestThinSampleHelpers(unittest.TestCase):
    def test_grid_steps_down_from_max(self):
        from viscometry.discovery.torque_ladder import thin_sample_rpm_grid

        self.assertEqual(thin_sample_rpm_grid(200.0, 4), [200.0, 190.0, 180.0, 170.0])
        self.assertEqual(thin_sample_rpm_grid(200.0, 1), [200.0])
        self.assertEqual(thin_sample_rpm_grid(200.0, 15)[-1], 60.0)
        self.assertEqual(len(thin_sample_rpm_grid(200.0, 99)), 15)
        self.assertEqual(thin_sample_rpm_grid(25.0, 6, step=10.0, rpm_min=0.1), [25.0, 15.0, 5.0])

    def test_trigger_threshold_is_first_rung_plus_tolerance(self):
        from viscometry.discovery.torque_ladder import is_thin_sample_torque

        self.assertTrue(is_thin_sample_torque(22.5, 20.0, tolerance_pct=2.5))
        self.assertTrue(is_thin_sample_torque(5.0, 20.0, tolerance_pct=2.5))
        self.assertFalse(is_thin_sample_torque(22.6, 20.0, tolerance_pct=2.5))
        self.assertFalse(is_thin_sample_torque(None, 20.0, tolerance_pct=2.5))

    def test_select_keeps_contiguous_speeds_at_or_above_floor(self):
        from viscometry.discovery.torque_ladder import select_thin_sample_rpms

        readings = {200.0: 1.2, 190.0: 1.1, 180.0: 1.0, 170.0: 0.9, 160.0: 5.0}
        self.assertEqual(
            select_thin_sample_rpms(readings, floor_pct=1.0, count=6),
            [180.0, 190.0, 200.0],
        )
        self.assertEqual(select_thin_sample_rpms({200.0: 0.5}, floor_pct=1.0, count=6), [])
        self.assertEqual(select_thin_sample_rpms({}, floor_pct=1.0, count=6), [])

    def test_config_loads_thin_sample_defaults(self):
        cfg = load_discovery_config()
        self.assertTrue(cfg.thin_sample_enabled)
        self.assertAlmostEqual(cfg.torque_floor_pct, 1.0)
        self.assertAlmostEqual(cfg.thin_sample_rpm_step, 10.0)


class TestLowSignalProbe(unittest.TestCase):
    def test_low_signal_mode_changes_settle_arguments(self):
        from viscometry.discovery.probe import (
            LOW_SIGNAL_SETTLE_MIN_TIME_S,
            make_probe_executor,
        )

        seen = []

        def fake_measure(client, rpm, z_mm, **kwargs):
            seen.append(kwargs)
            return [
                {"torque_percent": 2.0 + 0.01 * i, "elapsed_time": 5.0 * i} for i in range(7)
            ]

        probe = make_probe_executor(None, None, measure_torque_fn=fake_measure)
        probe(1, -65.0, 200.0)
        probe.set_low_signal_mode(True)
        probe(1, -65.0, 200.0)
        probe.set_low_signal_mode(False)
        probe(1, -65.0, 200.0)
        self.assertEqual(seen[0]["settle_min_time_s"], seen[2]["settle_min_time_s"])
        self.assertGreaterEqual(
            seen[1]["settle_min_time_s"], LOW_SIGNAL_SETTLE_MIN_TIME_S
        )
        self.assertGreater(seen[1]["settle_min_time_s"], seen[0]["settle_min_time_s"])

    def test_low_signal_mode_uses_wider_trailing_window(self):
        from viscometry.discovery.probe import make_probe_executor

        values = [9.0, 9.0, 1.0, 1.0, 1.0, 3.0, 3.0]

        def fake_measure(client, rpm, z_mm, **kwargs):
            return [{"torque_percent": v, "elapsed_time": 5.0 * i} for i, v in enumerate(values)]

        probe = make_probe_executor(None, None, measure_torque_fn=fake_measure)
        normal = probe(1, -65.0, 200.0)
        probe.set_low_signal_mode(True)
        wide = probe(1, -65.0, 200.0)
        self.assertAlmostEqual(normal, (1.0 + 3.0 + 3.0) / 3.0)
        self.assertAlmostEqual(wide, (1.0 + 1.0 + 1.0 + 3.0 + 3.0) / 5.0)


class TestHardwareEdgeDisplay(unittest.TestCase):
    def test_edge_in_claimed_window_kept_for_speeds_hidden_from_table(self):
        converged = {
            20.0: (100.82, 20.2),
            25.0: (124.51, 25.0),
            30.0: (149.13, 30.0),
            35.0: (174.26, 35.0),
            40.0: (199.08, 40.1),
        }
        edge = {"target_pct": 40.3, "rpm": 200.0, "torque": 40.3, "status": "on_target"}
        fields = _ladder_fields_from_converged(
            converged,
            (20.0, 25.0, 30.0, 35.0, 40.0, 45.0),
            tolerance_pct=2.5,
            max_screening_rpms=6,
            extra_rungs=[edge],
            unreachable_targets={45.0: "out_of_range"},
        )
        rungs = fields["screening_rungs"]
        forty_rows = [r for r in rungs if abs(float(r["target_pct"]) - 40.0) < 0.5]
        self.assertEqual(len(forty_rows), 1, rungs)
        self.assertAlmostEqual(float(forty_rows[0]["rpm"]), 199.08, places=2)
        self.assertFalse(any(abs(float(r["target_pct"]) - 40.3) < 1e-9 for r in rungs))
        self.assertIn(200.0, fields["screening_rpms"])


if __name__ == "__main__":
    unittest.main()
