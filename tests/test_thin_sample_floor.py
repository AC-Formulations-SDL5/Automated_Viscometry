"""Per-cell torque floor overrides used by the thin-sample discovery route."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

import viscometry.run.settings as run_settings


class TestEffectiveTorqueFloor(unittest.TestCase):
    def setUp(self):
        self._saved_threshold = run_settings.LOW_TORQUE_LIQUID_CONTACT_THRESHOLD_PCT
        run_settings.LOW_TORQUE_LIQUID_CONTACT_THRESHOLD_PCT = 10.0
        run_settings.clear_cell_torque_floor_overrides()

    def tearDown(self):
        run_settings.LOW_TORQUE_LIQUID_CONTACT_THRESHOLD_PCT = self._saved_threshold
        run_settings.clear_cell_torque_floor_overrides()

    def test_defaults_to_global_threshold(self):
        self.assertAlmostEqual(run_settings.effective_torque_floor(3), 10.0)
        self.assertAlmostEqual(run_settings.effective_torque_floor(), 10.0)

    def test_override_lowers_floor_for_that_cell_only(self):
        run_settings.set_cell_torque_floor_override(3, 1.0)
        self.assertAlmostEqual(run_settings.effective_torque_floor(3), 1.0)
        self.assertAlmostEqual(run_settings.effective_torque_floor(4), 10.0)

    def test_override_never_raises_floor_above_global(self):
        run_settings.set_cell_torque_floor_override(3, 25.0)
        self.assertAlmostEqual(run_settings.effective_torque_floor(3), 10.0)

    def test_clearing_removes_override(self):
        run_settings.set_cell_torque_floor_override(3, 1.0)
        run_settings.set_cell_torque_floor_override(3, None)
        self.assertAlmostEqual(run_settings.effective_torque_floor(3), 10.0)
        run_settings.set_cell_torque_floor_override(5, 1.0)
        run_settings.clear_cell_torque_floor_overrides()
        self.assertAlmostEqual(run_settings.effective_torque_floor(5), 10.0)


if __name__ == "__main__":
    unittest.main()
