"""Tests for live rheology adapter (pretrim, R² gate, cell-level prediction)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

import numpy as np

_ROOT = Path(__file__).resolve().parent


from viscometry.rheology.constants import FIT_R2_MIN, H_C_UNIVERSAL_MM
from viscometry.rheology.live_adapter import (
    filter_measurement_points,
    fit_sweep_drag,
    predict_cell_rheology,
    prepare_sweep_arrays,
    recompute_characterization_from_measurements,
)
from viscometry.rheology.prediction import drag_model_curve


def _sweep_rows(
    cell_id: int = 1,
    rpm: float = 10.0,
    *,
    A: float = 0.6,
    B: float = 0.05,
    n_points: int = 12,
    height_start: float = 1.0,
    height_step: float = 0.35,
    torque_scale: float = 1.0,
) -> list:
    hc = H_C_UNIVERSAL_MM
    rows = []
    for i in range(n_points):
        h = height_start + i * height_step
        d = float(drag_model_curve(h, A, B, hc))
        torque = d * rpm * torque_scale
        rows.append(
            {
                "cell_id": cell_id,
                "rpm": rpm,
                "height": h,
                "rotational_drag": d,
                "torque_percent": torque,
                "timestamp": float(i),
            }
        )
    return rows


class TestRheologyLiveAdapter(unittest.TestCase):
    def test_torque_floor_removes_pre_contact_points(self):
        low_torque = [
            {
                "height": 0.2,
                "rotational_drag": 0.01,
                "torque_percent": 5.0,
            },
            {
                "height": 0.4,
                "rotational_drag": 0.02,
                "torque_percent": 8.0,
            },
        ]
        good = _sweep_rows(n_points=10, torque_scale=50.0)
        points = low_torque + [{k: v for k, v in r.items() if k != "cell_id"} for r in good]
        h_norm, torque_pct, _d, _no, _pz, _pd = prepare_sweep_arrays(
            points, torque_floor_pct=25.0, hit_point_z=None
        )
        self.assertEqual(len(h_norm), 10)
        self.assertTrue(np.all(torque_pct >= 25.0))

    def test_thin_sample_torque_survives_low_floor_but_not_default(self):
        """A 1-5% sweep needs the thin-sample floor; the global 10% floor trims all of it."""
        points = [
            {
                "height": 1.0 + 0.35 * i,
                "rotational_drag": 0.01 * (i + 1),
                "torque_percent": 1.5 + 0.35 * i,  # 1.5% .. 4.65%
            }
            for i in range(10)
        ]
        h_low, _t, _d, _no, _pz, _pd = prepare_sweep_arrays(
            points, torque_floor_pct=1.0, hit_point_z=None
        )
        h_default, _t2, _d2, _no2, _pz2, _pd2 = prepare_sweep_arrays(
            points, torque_floor_pct=10.0, hit_point_z=None
        )
        self.assertEqual(len(h_low), 10)
        self.assertEqual(len(h_default), 0)

    def test_hit_point_filter_negative_z_keeps_shallower(self):
        """Machine descent: shallower Z is larger; keep hitpoint and gap above (h >= hitpoint_z)."""
        points = []
        for i in range(10):
            z = -65.20 - i * 0.02
            points.append(
                {
                    "height": z,
                    "rotational_drag": 1.0 + i * 0.05,
                    "torque_percent": 50.0,
                }
            )
        hitpoint_z = -65.28
        h_all, _t, _d, _no, pre_z_all, _pd = prepare_sweep_arrays(
            points, torque_floor_pct=0.0, hit_point_z=None
        )
        h_hit, _t2, _d2, _no2, pre_z_hit, _pd2 = prepare_sweep_arrays(
            points, torque_floor_pct=0.0, hit_point_z=hitpoint_z
        )
        self.assertEqual(len(h_all), 10)
        self.assertEqual(len(h_hit), 5)
        self.assertTrue(all(z >= hitpoint_z - 1e-9 for z in pre_z_hit))
        self.assertAlmostEqual(max(pre_z_hit), -65.20, places=2)
        self.assertAlmostEqual(min(pre_z_hit), hitpoint_z, places=2)
        # h_norm zeros to the labeled hit, not an arbitrary kept min
        self.assertAlmostEqual(_no2, hitpoint_z, places=6)
        self.assertAlmostEqual(float(np.min(h_hit)), 0.0, places=6)

    def test_prepare_sweep_zeros_to_labeled_hit_not_min_kept(self):
        """If hit sits between samples, h_norm=0 is still the labeled hit Z."""
        points = [
            {"height": -65.20, "rotational_drag": 1.0, "torque_percent": 40.0},
            {"height": -65.22, "rotational_drag": 1.1, "torque_percent": 42.0},
            {"height": -65.24, "rotational_drag": 1.2, "torque_percent": 44.0},
            {"height": -65.26, "rotational_drag": 1.3, "torque_percent": 46.0},
        ]
        hitpoint_z = -65.25  # between -65.24 and -65.26; deeper sample trimmed
        h_norm, _t, _d, norm_offset, pre_z, _pd = prepare_sweep_arrays(
            points, torque_floor_pct=0.0, hit_point_z=hitpoint_z
        )
        self.assertAlmostEqual(norm_offset, hitpoint_z, places=6)
        self.assertTrue(all(z >= hitpoint_z - 1e-9 for z in pre_z))
        self.assertTrue(np.all(h_norm >= -1e-9))
        # deepest kept is -65.24 → h_norm = 0.01 above labeled hit
        self.assertAlmostEqual(float(np.min(h_norm)), -65.24 - hitpoint_z, places=6)

    def test_r2_gate_rejects_noisy_flat_sweep(self):
        h = np.linspace(0.5, 4.0, 10)
        torque = np.full(10, 80.0) + np.random.default_rng(1).normal(0, 15.0, 10)
        result = fit_sweep_drag(h, torque, 10.0, 0.0, min_r2=FIT_R2_MIN)
        self.assertFalse(result["success"])
        self.assertIn("R²", result["error"] or "")

    def test_predict_cell_rheology_single_rpm_newtonian(self):
        data = _sweep_rows(rpm=12.0, A=0.55)
        per_rpm, summary = predict_cell_rheology(
            1, [12.0], data, torque_floor_pct=0.0, hit_point_z=None
        )
        self.assertTrue(per_rpm[12.0]["success"])
        self.assertTrue(summary["success"])
        self.assertEqual(summary["mode"], "newtonian")
        self.assertEqual(summary["regime"], "Newtonian")

    def test_newtonian_stat_trim_is_off_unless_requested(self):
        data = _sweep_rows(rpm=12.0, A=0.55, n_points=12)
        default, summary = predict_cell_rheology(
            1, [12.0], data, torque_floor_pct=0.0, hit_point_z=None
        )
        trimmed, _summary_trimmed = predict_cell_rheology(
            1,
            [12.0],
            data,
            torque_floor_pct=0.0,
            hit_point_z=None,
            apply_newtonian_stat_trim=True,
        )
        self.assertEqual(default[12.0]["drag_model"], "app_v6_hyperbola")
        self.assertEqual(default[12.0]["n_points_used"], 12)
        self.assertTrue(default[12.0]["success"])
        if summary.get("pathway") == "newtonian":
            self.assertEqual(trimmed[12.0]["drag_model"], "app_v6_hyperbola")
            self.assertLess(trimmed[12.0]["n_points_used"], default[12.0]["n_points_used"])
        else:
            self.assertEqual(trimmed[12.0]["n_points_used"], 12)

    def test_recompute_honors_per_cell_floor_and_trim(self):
        good = _sweep_rows(rpm=12.0, A=0.55, n_points=8, torque_scale=50.0)
        low = [
            {
                "cell_id": 1,
                "rpm": 12.0,
                "height": 0.2,
                "rotational_drag": 0.01,
                "torque_percent": 5.0,
                "timestamp": -1.0,
            }
        ]
        out = recompute_characterization_from_measurements(
            [1],
            low + good,
            torque_floor_pct=0.0,
            torque_floor_pct_by_cell={1: 25.0},
            newtonian_auto_trim_by_cell={1: False},
        )
        fit = out["1"]["12.0"]
        self.assertTrue(fit["success"], fit.get("error"))
        self.assertEqual(fit["n_points_used"], 8)

    def test_predict_cell_rheology_multi_rpm_powerlaw(self):
        data = []
        for rpm, A in ((5.0, 1.0), (15.0, 0.72), (30.0, 0.52)):
            data.extend(_sweep_rows(rpm=rpm, A=A))
        per_rpm, summary = predict_cell_rheology(
            1, [5.0, 15.0, 30.0], data, torque_floor_pct=0.0, hit_point_z=None
        )
        for rpm in (5.0, 15.0, 30.0):
            self.assertTrue(per_rpm[rpm]["success"], per_rpm[rpm].get("error"))
        self.assertTrue(summary["success"])
        self.assertIn(summary["pathway"], ("mild_shear_thinning", "strong_shear_thinning", "newtonian", "shear_thickening"))
        self.assertIn(summary["mode"], ("mixed", "stress_powerlaw", "newtonian", "powerlaw"))
        self.assertIn(summary["regime"], ("shear-thinning", "Newtonian", "shear-thickening"))

    def test_filter_measurement_points_excludes_heights(self):
        data = _sweep_rows(rpm=10.0, n_points=8, height_start=1.0, height_step=0.35)
        all_pts = filter_measurement_points(data, 1, 10.0)
        filtered = filter_measurement_points(
            data, 1, 10.0, excluded_heights=[1.0, 1.35]
        )
        self.assertEqual(len(all_pts), 8)
        self.assertEqual(len(filtered), 6)
        kept = {round(float(p["height"]), 3) for p in filtered}
        self.assertNotIn(1.0, kept)
        self.assertNotIn(1.35, kept)

    def test_predict_excludes_rpms_from_summary_but_keeps_fits(self):
        data = []
        for rpm, A in ((5.0, 1.0), (15.0, 0.72), (30.0, 0.52)):
            data.extend(_sweep_rows(rpm=rpm, A=A))
        per_rpm, summary = predict_cell_rheology(
            1,
            [5.0, 15.0, 30.0],
            data,
            torque_floor_pct=0.0,
            excluded_rpms=[30.0],
        )
        self.assertTrue(per_rpm[5.0]["success"])
        self.assertTrue(per_rpm[15.0]["success"])
        self.assertTrue(per_rpm[30.0]["success"])
        self.assertTrue(summary["success"])
        self.assertEqual(len(summary.get("A_per_rpm") or []), 2)

    def test_recompute_passes_exclusion_maps(self):
        data = []
        for rpm, A in ((5.0, 1.0), (15.0, 0.72), (30.0, 0.52)):
            data.extend(_sweep_rows(rpm=rpm, A=A))
        out = recompute_characterization_from_measurements(
            [1],
            data,
            torque_floor_pct=0.0,
            excluded_rpms_by_cell={1: [30.0]},
            excluded_heights_by_cell={1: [1.0]},
        )
        self.assertIn("1", out)
        self.assertTrue(out["1"]["__summary__"]["success"])

    def test_recompute_result_is_json_serializable(self):
        """Private numpy scratch fields must not break Flask jsonify."""
        import json

        data = []
        for rpm, A in ((5.0, 1.0), (15.0, 0.72), (30.0, 0.52)):
            data.extend(_sweep_rows(rpm=rpm, A=A))
        out = recompute_characterization_from_measurements(
            [1],
            data,
            torque_floor_pct=0.0,
            excluded_rpms_by_cell={1: [30.0]},
        )
        for key, fit in out["1"].items():
            if key == "__summary__":
                continue
            self.assertFalse(any(str(k).startswith("_") for k in fit.keys()))
        json.dumps(out)


if __name__ == "__main__":
    unittest.main()
