import time
import pathlib
import csv
import json
import glob
import os
import sys
import datetime
import traceback
import threading
import statistics
from typing import Any, Dict, List, Optional, Set, Tuple

from viscometry.hardware.cnc import CNC_Machine, CNCMotionError
from viscometry.hardware.viscometer.client import ViscometerClient
from viscometry.hardware.pump import PumpESP32
from viscometry.measurement.feedback import RotationalDragFeedbackController
from viscometry.web.app import web_interface
from viscometry.rheology.viscosity import (
    characterization_enabled,
    normalize_characterization_mode,
    normalize_viscosity_prediction_mode,
    predict_viscosity,
)
from viscometry.rheology.live_engine import CharacterizationManager
from viscometry.rheology.live_adapter import SUMMARY_KEY
from viscometry.discovery.probe import sample_window_should_stop
from viscometry.discovery.rpm_calibration import format_rpm
from viscometry.measurement.hitpoint import (
    extract_hitpoint,
    measured_hit_flags,
    resolve_calibration_rough_z,
    vote_stop_hit,
)
from viscometry.calibration.store import (
    is_calibrated, load_calibration, get_safe_z_for_cell, get_calibration_summary, clear_calibration
)
from viscometry.paths import WORKER32_DIR
from viscometry.run.settings import *
import viscometry.run.settings as run_settings
from viscometry.run.cells import global_cell_to_row_and_local, row_and_local_to_global_cell
from viscometry.run.export import (
    save_dynamic_analysis_data,
    save_partial_data,
    maybe_save_timeseries_data,
    is_partial_termination,
    count_z_levels,
    extract_latest_points_from_all_data,
    _liquid_skip_torque_label,
)


# Ensure progress prints appear in real time even when launched in buffered contexts.
# Ensure progress prints appear in real time even when launched in buffered contexts.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True, write_through=True)
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(line_buffering=True, write_through=True)

# Ensure progress prints appear in real time even when launched in buffered contexts.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True, write_through=True)
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(line_buffering=True, write_through=True)



# #region agent log helper
def _agent_debug_log(hypothesis_id: str, location: str, message: str, data: dict, run_id: str = "pre-fix-1") -> None:
    """Append a single NDJSON debug log line for this debug session."""
    try:
        import json as _json
        import time as _time

        payload = {
            "sessionId": "80a163",
            "id": f"log_{int(_time.time() * 1000)}_{hypothesis_id}",
            "timestamp": int(_time.time() * 1000),
            "location": location,
            "message": message,
            "data": data or {},
            "runId": run_id,
            "hypothesisId": hypothesis_id,
        }
        log_path = pathlib.Path(__file__).resolve().parents[2] / ".cursor" / "debug-80a163.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as f:
            f.write(_json.dumps(payload) + "\n")
    except Exception:
        # Logging must never interfere with runtime behavior.
        pass
# #endregion agent log helper


def _sanitize_experiment_slug(name: str) -> str:
    """Create a filename-safe slug for experiment output files."""
    cleaned = ''.join(ch if ch.isalnum() or ch in ('-', '_') else '_' for ch in (name or '').strip())
    cleaned = '_'.join(part for part in cleaned.split('_') if part)
    return cleaned[:80] if cleaned else "experiment"


_RUNTIME_SETTING_NAMES = (
    "EXPERIMENT_NAME",
    "TESTING_MODE",
    "SELECTED_ROWS",
    "SELECTED_CELLS",
    "LIDS_ON_CELLS",
    "TEST_RPMS",
    "CELL_RPM_MAP",
    "CELL_CONTENT_MAP",
    "Z_STEP_SIZE",
    "DWELL_SECONDS",
    "INTER_RPM_PAUSE",
    "MEASUREMENT_DURATION",
    "SAMPLE_INTERVAL",
    "SMART_EARLY_EXIT_ENABLED",
    "FAIL_SAFE_ENABLED",
    "VOTE_HIT_ENABLED",
    "SMART_CV_THRESHOLD",
    "SMART_WINDOW_SIZE",
    "FEEDBACK_CONTROL_ENABLED",
    "MIN_DATA_POINTS_FOR_TREND",
    "R2_DRAG_MIN",
    "R2_CV_MIN",
    "R2_SLOPE_MIN",
    "HIT_POINT_CONFIDENCE_THRESHOLD",
    "TORQUE_BREAK_THRESHOLD",
    "WEIGHT_2ND_DERIV_DRAG",
    "WEIGHT_2ND_DERIV_CV",
    "WEIGHT_2ND_DERIV_SLOPE",
    "WEIGHT_R2_DRAG",
    "WEIGHT_R2_CV",
    "WEIGHT_R2_SLOPE",
    "BASELINE_N_CALIBRATION",
    "BASELINE_Z_THRESHOLD",
    "CALIBRATION_MODE",
    "RECALIBRATE_INDIVIDUAL_CELLS",
    "RECALIBRATION_IGNORE_MAX_Z_TRAVEL",
    "LOW_TORQUE_LIQUID_CONTACT_SKIP_ENABLED",
    "LOW_TORQUE_LIQUID_CONTACT_THRESHOLD_PCT",
    "VISCOSITY_PREDICTION_MODE",
    "CHARACTERIZATION_MODE",
    "SAVE_ALL_SAMPLE_DATA",
    "Z_START_OFFSET_MM",
    "DISCOVERY_MODE_ENABLED",
    "DISCOVERY_PROBE_DURATION_S",
    "DISCOVERY_DUCK_TORQUE_PCT",
    "DISCOVERY_DUCK_RECOVERY_ENABLED",
    "DISCOVERY_DUCK_RECOVERY_TARGET_PCT",
    "DISCOVERY_DUCK_RECOVERY_TIMEOUT_S",
    "DISCOVERY_DUCK_RECOVERY_PLATEAU_RATE",
    "DISCOVERY_HANDOFF_PAUSE_S",
    "DISCOVERY_PROCEED_WITH_RUN",
    "MAX_SCREENING_RPMS",
    "DISCOVERY_ETA_GUESS_MAP",
    "RECALIBRATION_CELLS",
)


def _sync_controller_runtime_settings() -> None:
    """Mirror run_settings module attrs into this module's star-import namespace."""
    g = globals()
    rs = run_settings
    for name in _RUNTIME_SETTING_NAMES:
        g[name] = getattr(rs, name)


def apply_runtime_settings_from_web():
    """Synchronize module-level run settings from the web interface."""
    rs = run_settings
    web_settings = web_interface.get_runtime_settings()

    rs.EXPERIMENT_NAME = str(web_settings.get('experiment_name', rs.EXPERIMENT_NAME) or '').strip()
    rs.TESTING_MODE = web_settings.get('testing_mode', rs.TESTING_MODE)
    rs.SELECTED_ROWS = web_settings.get('selected_rows', rs.SELECTED_ROWS)
    rs.SELECTED_CELLS = web_settings.get('selected_cells', rs.SELECTED_CELLS)
    raw_lids = web_settings.get('lids_on_cells', rs.LIDS_ON_CELLS)
    lids_on: list[int] = []
    if isinstance(raw_lids, list):
        for cell in raw_lids:
            try:
                cell_id = int(cell)
            except (TypeError, ValueError):
                continue
            if 1 <= cell_id <= 18:
                lids_on.append(cell_id)
    rs.LIDS_ON_CELLS = sorted(set(lids_on))
    rs.TEST_RPMS = web_settings.get('test_rpms', rs.TEST_RPMS)
    raw_map = web_settings.get('cell_rpm_map', {})
    rs.CELL_RPM_MAP = {int(k): v for k, v in raw_map.items() if v}
    raw_content_map = web_settings.get('cell_content_map', {})
    rs.CELL_CONTENT_MAP = {
        int(k): str(v).strip()
        for k, v in raw_content_map.items()
        if str(v).strip()
    }
    rs.Z_STEP_SIZE = float(web_settings.get('z_step_size', rs.Z_STEP_SIZE))
    rs.DWELL_SECONDS = float(web_settings.get('dwell_seconds', rs.DWELL_SECONDS))
    rs.INTER_RPM_PAUSE = float(web_settings.get('inter_rpm_pause', rs.INTER_RPM_PAUSE))
    rs.MEASUREMENT_DURATION = float(web_settings.get('measurement_duration', rs.MEASUREMENT_DURATION))
    rs.SAMPLE_INTERVAL = float(web_settings.get('sample_interval', rs.SAMPLE_INTERVAL))
    rs.SMART_EARLY_EXIT_ENABLED = bool(web_settings.get('smart_early_exit_enabled', rs.SMART_EARLY_EXIT_ENABLED))
    rs.FAIL_SAFE_ENABLED = bool(web_settings.get('fail_safe_enabled', rs.FAIL_SAFE_ENABLED))
    rs.VOTE_HIT_ENABLED = bool(web_settings.get('vote_hit_enabled', rs.VOTE_HIT_ENABLED))
    rs.SMART_CV_THRESHOLD = float(web_settings.get('smart_cv_threshold', rs.SMART_CV_THRESHOLD))
    rs.SMART_WINDOW_SIZE = max(2, int(web_settings.get('smart_window_size', rs.SMART_WINDOW_SIZE)))
    rs.FEEDBACK_CONTROL_ENABLED = bool(web_settings.get('feedback_control_enabled', rs.FEEDBACK_CONTROL_ENABLED))
    rs.MIN_DATA_POINTS_FOR_TREND = int(web_settings.get('min_data_points_for_trend', rs.MIN_DATA_POINTS_FOR_TREND))
    rs.R2_DRAG_MIN = float(web_settings.get('r2_drag_min', rs.R2_DRAG_MIN))
    rs.R2_CV_MIN = float(web_settings.get('r2_cv_min', rs.R2_CV_MIN))
    rs.R2_SLOPE_MIN = float(web_settings.get('r2_slope_min', rs.R2_SLOPE_MIN))
    rs.HIT_POINT_CONFIDENCE_THRESHOLD = float(web_settings.get('hit_point_confidence_threshold', rs.HIT_POINT_CONFIDENCE_THRESHOLD))
    rs.TORQUE_BREAK_THRESHOLD = float(web_settings.get('torque_break_threshold', rs.TORQUE_BREAK_THRESHOLD))
    rs.WEIGHT_2ND_DERIV_DRAG = float(web_settings.get('weight_2nd_deriv_drag', rs.WEIGHT_2ND_DERIV_DRAG))
    rs.WEIGHT_2ND_DERIV_CV = float(web_settings.get('weight_2nd_deriv_cv', rs.WEIGHT_2ND_DERIV_CV))
    rs.WEIGHT_2ND_DERIV_SLOPE = float(web_settings.get('weight_2nd_deriv_slope', rs.WEIGHT_2ND_DERIV_SLOPE))
    rs.WEIGHT_R2_DRAG = float(web_settings.get('weight_r2_drag', rs.WEIGHT_R2_DRAG))
    rs.WEIGHT_R2_CV = float(web_settings.get('weight_r2_cv', rs.WEIGHT_R2_CV))
    rs.WEIGHT_R2_SLOPE = float(web_settings.get('weight_r2_slope', rs.WEIGHT_R2_SLOPE))
    rs.BASELINE_N_CALIBRATION = int(web_settings.get('baseline_n_calibration', rs.BASELINE_N_CALIBRATION))
    rs.BASELINE_Z_THRESHOLD = float(web_settings.get('baseline_z_threshold', rs.BASELINE_Z_THRESHOLD))
    rs.CALIBRATION_MODE = bool(web_settings.get('calibration_mode', False))
    rs.RECALIBRATE_INDIVIDUAL_CELLS = bool(web_settings.get('recalibrate_individual_cells', False))
    rs.RECALIBRATION_IGNORE_MAX_Z_TRAVEL = bool(
        web_settings.get('recalibration_ignore_max_z_travel', rs.RECALIBRATION_IGNORE_MAX_Z_TRAVEL)
    )
    rs.LOW_TORQUE_LIQUID_CONTACT_SKIP_ENABLED = bool(
        web_settings.get('low_torque_liquid_contact_skip_enabled', rs.LOW_TORQUE_LIQUID_CONTACT_SKIP_ENABLED)
    )
    rs.LOW_TORQUE_LIQUID_CONTACT_THRESHOLD_PCT = float(
        web_settings.get('low_torque_liquid_contact_threshold_pct', rs.LOW_TORQUE_LIQUID_CONTACT_THRESHOLD_PCT)
    )
    # Thin-sample discovery sets per-cell floors during the run; start each run clean.
    rs.clear_cell_torque_floor_overrides()
    rs.VISCOSITY_PREDICTION_MODE = normalize_viscosity_prediction_mode(
        web_settings.get('viscosity_prediction_mode'),
        legacy_enabled=web_settings.get('predicted_viscosity_enabled'),
    )
    rs.CHARACTERIZATION_MODE = normalize_characterization_mode(
        web_settings.get('characterization_mode'),
        legacy_enabled=web_settings.get('characterization_enabled'),
        viscosity_prediction_mode=web_settings.get('viscosity_prediction_mode'),
        predicted_viscosity_enabled=web_settings.get('predicted_viscosity_enabled'),
    )
    if rs.CHARACTERIZATION_MODE == "on":
        rs.VISCOSITY_PREDICTION_MODE = "on"
    rs.SAVE_ALL_SAMPLE_DATA = bool(web_settings.get('save_all_sample_data', rs.SAVE_ALL_SAMPLE_DATA))
    try:
        z_offset = float(web_settings.get('z_start_offset_mm', rs.Z_START_OFFSET_MM))
        if not (-1.0 <= z_offset <= 3.0):
            z_offset = 0.4
        rs.Z_START_OFFSET_MM = z_offset
    except (TypeError, ValueError):
        rs.Z_START_OFFSET_MM = 0.4
    rs.DISCOVERY_MODE_ENABLED = bool(web_settings.get('discovery_mode_enabled', False))
    rs.DISCOVERY_PROBE_DURATION_S = float(web_settings.get('discovery_probe_duration_s', rs.DISCOVERY_PROBE_DURATION_S))
    try:
        duck_pct = float(web_settings.get('discovery_duck_torque_pct', rs.DISCOVERY_DUCK_TORQUE_PCT))
        rs.DISCOVERY_DUCK_TORQUE_PCT = max(1.0, min(100.0, duck_pct))
    except (TypeError, ValueError):
        rs.DISCOVERY_DUCK_TORQUE_PCT = 80.0
    rs.DISCOVERY_DUCK_RECOVERY_ENABLED = bool(web_settings.get('discovery_duck_recovery_enabled', rs.DISCOVERY_DUCK_RECOVERY_ENABLED))
    try:
        target_pct = float(web_settings.get('discovery_duck_recovery_target_pct', rs.DISCOVERY_DUCK_RECOVERY_TARGET_PCT))
        rs.DISCOVERY_DUCK_RECOVERY_TARGET_PCT = max(1.0, min(50.0, target_pct))
    except (TypeError, ValueError):
        rs.DISCOVERY_DUCK_RECOVERY_TARGET_PCT = 10.0
    try:
        rec_timeout = float(web_settings.get('discovery_duck_recovery_timeout_s', rs.DISCOVERY_DUCK_RECOVERY_TIMEOUT_S))
        rs.DISCOVERY_DUCK_RECOVERY_TIMEOUT_S = max(5.0, min(300.0, rec_timeout))
    except (TypeError, ValueError):
        rs.DISCOVERY_DUCK_RECOVERY_TIMEOUT_S = 90.0
    try:
        plat_rate = float(web_settings.get('discovery_duck_recovery_plateau_rate', rs.DISCOVERY_DUCK_RECOVERY_PLATEAU_RATE))
        rs.DISCOVERY_DUCK_RECOVERY_PLATEAU_RATE = max(0.001, min(2.0, plat_rate))
    except (TypeError, ValueError):
        rs.DISCOVERY_DUCK_RECOVERY_PLATEAU_RATE = 0.1
    try:
        pause_s = float(web_settings.get('discovery_handoff_pause_s', rs.DISCOVERY_HANDOFF_PAUSE_S))
        rs.DISCOVERY_HANDOFF_PAUSE_S = max(0.0, pause_s)
    except (TypeError, ValueError):
        rs.DISCOVERY_HANDOFF_PAUSE_S = 10.0
    rs.DISCOVERY_PROCEED_WITH_RUN = True
    try:
        from viscometry.discovery.torque_ladder import clamp_max_screening_rpms

        rs.MAX_SCREENING_RPMS = clamp_max_screening_rpms(
            web_settings.get('max_screening_rpms', rs.MAX_SCREENING_RPMS)
        )
    except Exception:
        rs.MAX_SCREENING_RPMS = 6
    raw_eta_map = web_settings.get('discovery_eta_guess_map', {})
    rs.DISCOVERY_ETA_GUESS_MAP = {}
    if isinstance(raw_eta_map, dict):
        for cell_key, eta_val in raw_eta_map.items():
            try:
                cell_id = int(cell_key)
            except (TypeError, ValueError):
                continue
            if eta_val in (None, ''):
                rs.DISCOVERY_ETA_GUESS_MAP[cell_id] = None
            else:
                try:
                    rs.DISCOVERY_ETA_GUESS_MAP[cell_id] = float(eta_val)
                except (TypeError, ValueError):
                    continue
    if rs.DISCOVERY_MODE_ENABLED:
        rs.LOW_TORQUE_LIQUID_CONTACT_SKIP_ENABLED = False
    if rs.CALIBRATION_MODE or rs.RECALIBRATE_INDIVIDUAL_CELLS:
        rs.LOW_TORQUE_LIQUID_CONTACT_SKIP_ENABLED = False
    raw_recalibration_cells = web_settings.get('recalibration_cells', {})
    normalized_recalibration_cells: Dict[int, Optional[float]] = {}
    if isinstance(raw_recalibration_cells, dict):
        for cell_id, maybe_z in raw_recalibration_cells.items():
            try:
                normalized_cell_id = int(cell_id)
            except (TypeError, ValueError):
                continue
            if maybe_z in (None, ''):
                normalized_recalibration_cells[normalized_cell_id] = None
            else:
                try:
                    normalized_recalibration_cells[normalized_cell_id] = float(maybe_z)
                except (TypeError, ValueError):
                    normalized_recalibration_cells[normalized_cell_id] = None
    rs.RECALIBRATION_CELLS = normalized_recalibration_cells
    _sync_controller_runtime_settings()


def get_rpms_for_cell(global_cell: int) -> List[float]:
    """Return the RPM list for a specific cell.

    In custom mode, uses CELL_RPM_MAP if an entry exists for this cell,
    otherwise falls back to the global TEST_RPMS list.
    In full/row mode, always returns TEST_RPMS.
    """
    if TESTING_MODE == "custom" and global_cell in CELL_RPM_MAP:
        return CELL_RPM_MAP[global_cell]
    return TEST_RPMS


def sleep_with_stop(seconds: float, check_interval: float = 0.25):
    """Sleep in short intervals so a web stop request can interrupt the run."""
    deadline = time.time() + max(0.0, seconds)
    while time.time() < deadline:
        if web_interface.should_stop():
            raise KeyboardInterrupt("Stop requested from web interface")
        time.sleep(min(check_interval, max(0.0, deadline - time.time())))


def raise_if_stop_requested():
    """Raise KeyboardInterrupt if the web UI has requested a stop."""
    if web_interface.should_stop():
        raise KeyboardInterrupt("Stop requested from web interface")




def _run_in_thread(fn, *args, **kwargs) -> threading.Thread:
    """Launch fn(*args, **kwargs) in a daemon thread and return the thread object."""
    t = threading.Thread(target=fn, args=args, kwargs=kwargs, daemon=True)
    t.start()
    return t


_PUMP_IO_LOCK = threading.Lock()


def _safe_pump_send_tag(pump: PumpESP32, command: bytes):
    """Serialize raw pump serial writes to avoid concurrent access collisions."""
    with _PUMP_IO_LOCK:
        pump.send_tag(command)


def _reliable_pump_command(pump: PumpESP32, command: bytes, description: str) -> bool:
    """Send pump command with acknowledgment and status verification (module-level)."""
    raise_if_stop_requested()
    print(f"  Executing: {description}")
    with _PUMP_IO_LOCK:
        if hasattr(pump, 'send_command_with_ack'):
            success = pump.send_command_with_ack(
                command,
                timeout=3.0,
                max_retries=3,
                should_abort=web_interface.should_stop,
            )
            if success:
                print(f"  SUCCESS: {description}")
                return True
            else:
                print(f"  FAILED with ACK: {description}, trying legacy mode...")
                raise_if_stop_requested()
        pump.send_tag(command)
    sleep_with_stop(0.5)
    if hasattr(pump, 'get_status'):
        status = pump.get_status()
        if status and len(status) > 0:
            print(f"  Status after command: {status}")
    print(f"  LEGACY: {description} sent (no verification)")
    return True


def get_selected_cells():
    """Get the list of cells to test based on configuration parameters"""
    if RECALIBRATE_INDIVIDUAL_CELLS:
        # Individual cell recalibration mode: only recalibrate specified cells
        selected = list(RECALIBRATION_CELLS.keys()) if RECALIBRATION_CELLS else []
        selected.sort()
        return "recalibration", selected
    if CALIBRATION_MODE:
        # Calibration always runs all 18 cells
        return "calibration", list(range(1, 19))
    if TESTING_MODE == "full":
        return "full", list(range(1, 19))
    
    elif TESTING_MODE == "row":
        # Validate rows
        for row in SELECTED_ROWS:
            if row not in [1, 2, 3]:
                raise ValueError(f"Invalid row number in SELECTED_ROWS: {row}. Must be 1, 2, or 3.")
        
        # Convert rows to global cell numbers
        global_cells = []
        for row in SELECTED_ROWS:
            for local_cell in range(1, 7):
                global_cells.append(row_and_local_to_global_cell(row, local_cell))
        
        global_cells.sort()
        return "row", global_cells
    
    elif TESTING_MODE == "custom":
        # Validate cells
        for cell in SELECTED_CELLS:
            if cell < 1 or cell > 18:
                raise ValueError(f"Invalid cell number in SELECTED_CELLS: {cell}. Must be between 1 and 18.")
        
        custom_cells = sorted(SELECTED_CELLS)
        return "custom", custom_cells
    
    else:
        raise ValueError(f"Invalid TESTING_MODE: {TESTING_MODE}. Must be 'full', 'row', or 'custom'.")


def _resolve_scrub_params(
    scrub_feed: Optional[int] = None,
    scrub_count: Optional[int] = None,
    scrub_dwell_s: Optional[float] = None,
    *,
    fast_scrub: bool = False,
) -> Tuple[int, int, float]:
    """Return (feed, count, dwell_s) for wash-station X oscillations."""
    feed = int(
        scrub_feed
        if scrub_feed is not None
        else (WASH_SCRUB_FEED_FAST if fast_scrub else WASH_SCRUB_FEED)
    )
    count = int(scrub_count if scrub_count is not None else WASH_SCRUB_COUNT)
    dwell = float(
        scrub_dwell_s
        if scrub_dwell_s is not None
        else (WASH_SCRUB_DWELL_S_FAST if fast_scrub else WASH_SCRUB_DWELL_S)
    )
    if feed < 100:
        raise ValueError(f"scrub_feed must be >= 100 mm/min, got {feed}")
    if count < 1:
        raise ValueError(f"scrub_count must be >= 1, got {count}")
    if dwell < 0:
        raise ValueError(f"scrub_dwell_s must be >= 0, got {dwell}")
    return feed, count, dwell


def perform_washing_sequence(
    cnc: CNC_Machine,
    pump: PumpESP32,
    global_cell: int,
    fill_thread: Optional[threading.Thread] = None,
    *,
    scrub_feed: Optional[int] = None,
    scrub_count: Optional[int] = None,
    scrub_dwell_s: Optional[float] = None,
    fast_scrub: bool = False,
):
    """
    Washing sequence with concurrent fill/drain overlap.

    PRE-CONDITION: CNC has retracted to safe Z at the cell XY (_finish_cell_measurement).
    _pump_fill_station1() and _motor1_start() may already be running in background threads
    started only after successful retract.

    Optional scrub_* / fast_scrub knobs only affect CNC oscillation feed, cycle count,
    and inter-stroke dwell. Station 2 dry-scrub remains part of the sequence.
    """
    feed, cycles, dwell_s = _resolve_scrub_params(
        scrub_feed, scrub_count, scrub_dwell_s, fast_scrub=fast_scrub
    )
    print(
        f"\nStarting Washing Sequence for Cell {global_cell} "
        f"(concurrent-overlap mode, scrub feed={feed}, cycles={cycles}, dwell={dwell_s:.2f}s)"
    )
    web_interface.update_status(f"Washing after Cell {global_cell}")
    drain_thread: Optional[threading.Thread] = None

    try:
        raise_if_stop_requested()

        print(f"Step W1: Moving CNC to above Wash Station 1 (X={WASH_STATION1_X}, Y={WASH_STATION1_Y}, Z=0)")
        web_interface.update_status("Wash Station 1: travelling (station pre-filling)")
        web_interface.update_position(WASH_STATION1_X, WASH_STATION1_Y, 0)
        cnc.move_to_point_safe(WASH_STATION1_X, WASH_STATION1_Y, 0, speed=3000)
        if fill_thread and fill_thread.is_alive():
            wait_timeout = STATION1_FILL_DURATION + 10
            print(f"Waiting for concurrent Station 1 fill to complete (up to {wait_timeout} s)...")
            fill_thread.join(timeout=wait_timeout)
            if fill_thread.is_alive():
                print("WARNING: Fill thread still running after timeout — continuing with wash motion.")

        print("Step W2: Lowering CNC into Wash Station 1 (station pre-filled)...")
        web_interface.update_status("Wash Station 1: scrubbing")
        cnc.move_to_point(WASH_STATION1_X, WASH_STATION1_Y, WASH_STATION1_Z, speed=1000)

        print(f"Step W3: Performing {cycles} oscillating wash movements (feed={feed})...")
        for i in range(cycles):
            raise_if_stop_requested()
            print(f"  Oscillation {i+1}/{cycles}: Moving to X=390")
            cnc.move_to_point(390, WASH_STATION1_Y, WASH_STATION1_Z, speed=feed)
            if dwell_s > 0:
                sleep_with_stop(dwell_s)
            print(f"  Oscillation {i+1}/{cycles}: Moving back to X={WASH_STATION1_X}")
            cnc.move_to_point(WASH_STATION1_X, WASH_STATION1_Y, WASH_STATION1_Z, speed=feed)
            if dwell_s > 0:
                sleep_with_stop(dwell_s)

        print("Step W4: Raising CNC from Station 1 and starting concurrent drain...")
        web_interface.update_status("Wash Station 1: draining (concurrent)")
        cnc.move_to_point(WASH_STATION1_X, WASH_STATION1_Y, 0, speed=500)
        drain_thread = _run_in_thread(_drain_station1, pump)
        _reliable_pump_command(pump, b"SM1", "Stop Motor 1 (post-scrub)")

        print(f"Step W5: Moving CNC to Wash Station 2 (X={WASH_STATION2_X}, Y={WASH_STATION2_Y}, Z=0)")
        web_interface.update_status("Wash Station 2: travelling | Drying Station: travelling")
        cnc.move_to_point_safe(WASH_STATION2_X, WASH_STATION2_Y, 0, speed=3000)

        print("Step W6: Starting Motor M2 and lowering into Wash Station 2...")
        _reliable_pump_command(pump, b"M2", "Start Motor 2")
        web_interface.update_status("Wash Station 2: scrubbing | Drying Station: scrubbing")
        cnc.move_to_point(WASH_STATION2_X, WASH_STATION2_Y, WASH_STATION2_Z, speed=1000)

        print(f"Step W7: Performing {cycles} oscillating dry-scrub movements (feed={feed})...")
        for i in range(cycles):
            raise_if_stop_requested()
            print(f"  Oscillation {i+1}/{cycles}: Moving to X=390")
            cnc.move_to_point(390, WASH_STATION2_Y, WASH_STATION2_Z, speed=feed)
            if dwell_s > 0:
                sleep_with_stop(dwell_s)
            print(f"  Oscillation {i+1}/{cycles}: Moving back to X={WASH_STATION2_X}")
            cnc.move_to_point(WASH_STATION2_X, WASH_STATION2_Y, WASH_STATION2_Z, speed=feed)
            if dwell_s > 0:
                sleep_with_stop(dwell_s)

        print("Step W8: Raising CNC from Station 2 and stopping Motor M2...")
        cnc.move_to_point(WASH_STATION2_X, WASH_STATION2_Y, 0, speed=500)
        _reliable_pump_command(pump, b"SM2", "Stop Motor 2")

        if drain_thread and drain_thread.is_alive():
            wait_timeout = STATION1_DRAIN_DURATION + 10
            print(f"Step W9: Waiting for Station 1 drain to complete (up to {wait_timeout} s)...")
            drain_thread.join(timeout=wait_timeout)
            if drain_thread.is_alive():
                print("WARNING: Drain thread did not finish within timeout — continuing.")

        print(f"Washing Sequence completed for Cell {global_cell}")

        if hasattr(pump, 'get_status'):
            final_status = pump.get_status()
            if final_status and any(final_status.values()):
                print(f"WARNING: Components still active after wash: {final_status}")
                _safe_pump_send_tag(pump, b"0")
                sleep_with_stop(1)

    except Exception as e:
        print(f"Error during washing sequence for Cell {global_cell}: {e}")
        try:
            print("Executing emergency stop...")
            _safe_pump_send_tag(pump, b"0")
            sleep_with_stop(2)
            cnc.move_to_point(WASH_STATION1_X, WASH_STATION1_Y, 0, speed=500)
        except Exception as cleanup_error:
            print(f"Error during cleanup: {cleanup_error}")
        raise


def _set_wash_trial_phase(phase: str) -> None:
    """Best-effort UI phase update for an in-flight Testing-tab wash trial."""
    try:
        wt = getattr(web_interface, "wash_trial", None)
        if wt is not None:
            wt.phase = str(phase)
    except Exception:
        pass


def run_wash_trial_dirty_and_wash(
    cnc: CNC_Machine,
    pump: PumpESP32,
    global_cell: int,
    *,
    fast_scrub: bool = False,
    dip_offset_mm: float = WASH_TRIAL_DIP_OFFSET_MM,
    dip_dwell_s: float = WASH_TRIAL_DIP_DWELL_S,
) -> Dict[str, Any]:
    """
    Testing-tab solvent trial: dip spindle into a calibrated cell, then run the
    standard wash (+ dry) sequence. Does not start the viscometer.
    """
    try:
        cell_id = int(global_cell)
    except (TypeError, ValueError) as exc:
        raise ValueError("Cell must be between 1 and 18.") from exc
    if cell_id < 1 or cell_id > 18:
        raise ValueError("Cell must be between 1 and 18.")

    cal = load_calibration()
    cells = cal.get("cells", {}) if isinstance(cal, dict) else {}
    cal_key = str(cell_id)
    if cal_key not in cells:
        raise ValueError(
            f"Cell {cell_id} is not calibrated — wash trial requires a rough hitpoint."
        )
    try:
        rough_z = float(cells[cal_key])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Cell {cell_id} has an invalid calibration Z.") from exc

    offset = float(dip_offset_mm)
    if offset < 0:
        raise ValueError("dip_offset_mm must be >= 0")
    dip_z = rough_z + offset
    row_number, local_cell = global_cell_to_row_and_local(cell_id)

    print(
        f"\nWash trial: Cell {cell_id} dip at Z={dip_z:.3f} "
        f"(rough {rough_z:.3f} + {offset:.3f} mm), fast_scrub={fast_scrub}"
    )
    web_interface.set_current_cell(cell_id)
    _set_wash_trial_phase("dipping")
    web_interface.update_status(
        f"Wash trial: dipping Cell {cell_id} at Z={dip_z:.3f} (dirty spindle)"
    )

    raise_if_stop_requested()
    x_pos, y_pos, _ = move_to_cell_position(cnc, row_number, local_cell, dip_z)
    web_interface.update_position(x_pos, y_pos, dip_z)
    sleep_with_stop(float(dip_dwell_s))

    raise_if_stop_requested()
    _set_wash_trial_phase("retracting")
    web_interface.update_status(f"Wash trial: retracting from Cell {cell_id}")
    cnc.retract_z_at_cell(x_pos, y_pos, z_safe=0, speed=Z_FEED_RATE)
    sleep_with_stop(1)
    web_interface.update_position(x_pos, y_pos, 0)

    raise_if_stop_requested()
    _set_wash_trial_phase("washing")
    web_interface.update_status(
        f"Wash trial: pre-filling wash station after Cell {cell_id}"
    )
    fill_thread = _run_in_thread(_pump_fill_station1, pump)
    _run_in_thread(_motor1_start, pump)

    perform_washing_sequence(
        cnc,
        pump,
        cell_id,
        fill_thread=fill_thread,
        fast_scrub=bool(fast_scrub),
    )
    _set_wash_trial_phase("idle")
    web_interface.update_status(f"Wash trial complete for Cell {cell_id}")
    return {
        "cell": cell_id,
        "rough_z": rough_z,
        "dip_z": dip_z,
        "dip_offset_mm": offset,
        "fast_scrub": bool(fast_scrub),
    }

def _cell_xy_for_global(global_cell: int) -> Tuple[int, float, float]:
    """Return (row_number, x_pos, y_pos) for a global cell id."""
    row_number, local_cell = global_cell_to_row_and_local(global_cell)
    base_x = None
    for row in ROWS:
        if row['row_number'] == row_number:
            base_x = row['base_x']
            break
    if base_x is None:
        raise ValueError(f"Invalid row for cell {global_cell}")
    x_pos = base_x
    y_pos = BASE_Y + (local_cell - 1) * Y_OFFSET
    # #region agent log
    _agent_debug_log(
        hypothesis_id="H1",
        location="run/controller.py:_cell_xy_for_global",
        message="Computed XY for global cell",
        data={
            "global_cell": global_cell,
            "row_number": row_number,
            "local_cell": local_cell,
            "x_pos": x_pos,
            "y_pos": y_pos,
        },
    )
    # #endregion agent log
    return row_number, x_pos, y_pos


def _finish_cell_measurement(
    cnc: CNC_Machine,
    client: ViscometerClient,
    pump: Optional[PumpESP32],
    global_cell: int,
    exit_reason: str,
    start_wash_prefill: bool,
) -> Tuple[Optional[threading.Thread], bool, str]:
    """
    Retract CNC to safe Z, stop viscometer, optionally start wash prefill threads.

    Returns (fill_thread, cnc_retracted_ok, exit_reason).
    """
    fill_thread: Optional[threading.Thread] = None
    cnc_retracted_ok = False
    _, x_pos, y_pos = _cell_xy_for_global(global_cell)

    try:
        raise_if_stop_requested()
    except KeyboardInterrupt:
        exit_reason = "user_stop"

    print(
        f"Cell {global_cell}: CNC retract to safe Z at X={x_pos}, Y={y_pos}, Z=0 "
        f"(exit_reason={exit_reason})"
    )
    # #region agent log
    _agent_debug_log(
        hypothesis_id="H2",
        location="run/controller.py:_finish_cell_measurement",
        message="Begin retract to safe Z",
        data={
            "global_cell": global_cell,
            "x_pos": x_pos,
            "y_pos": y_pos,
            "exit_reason": exit_reason,
        },
    )
    # #endregion agent log
    web_interface.update_status(f"Cell {global_cell}: retracting to safe Z")

    try:
        retract_allow_abort = exit_reason != "user_stop"
        cnc.retract_z_at_cell(
            x_pos,
            y_pos,
            z_safe=0,
            speed=Z_FEED_RATE,
            allow_abort=retract_allow_abort,
        )
        sleep_with_stop(1)
        cnc_retracted_ok = True
        print(f"Cell {global_cell} returned to safe Z position (CNC retract OK)")
        web_interface.update_position(x_pos, y_pos, 0)
    except KeyboardInterrupt:
        exit_reason = "user_stop"
        print(f"Cell {global_cell}: CNC retract cancelled (stop requested)")
    except CNCMotionError as e:
        print(f"Cell {global_cell}: CNC retract failed: {e}")
        web_interface.update_status(f"Cell {global_cell}: CNC retract failed — wash skipped")
    # #region agent log
    _agent_debug_log(
        hypothesis_id="H2",
        location="run/controller.py:_finish_cell_measurement",
        message="Retract to safe Z result",
        data={
            "global_cell": global_cell,
            "x_pos": x_pos,
            "y_pos": y_pos,
            "exit_reason": exit_reason,
            "cnc_retracted_ok": cnc_retracted_ok,
        },
    )
    # #endregion agent log

    client.safe_stop(reason=f"Cell {global_cell} finish", soft=True)

    if (
        start_wash_prefill
        and pump is not None
        and cnc_retracted_ok
        and exit_reason != "user_stop"
    ):
        web_interface.update_status(
            f"Cell {global_cell}: last measurement done — pre-filling wash station"
        )
        print("[CONCURRENT] CNC retract OK — starting pump fill + motor start...")
        fill_thread = _run_in_thread(_pump_fill_station1, pump)
        _run_in_thread(_motor1_start, pump)
    elif pump is not None and not cnc_retracted_ok:
        try:
            print(f"Cell {global_cell}: emergency pump stop (retract failed, no wash prefill)")
            _safe_pump_send_tag(pump, b"0")
        except Exception:
            pass

    return fill_thread, cnc_retracted_ok, exit_reason


def move_to_cell_position(cnc: CNC_Machine, row_number: int, local_cell_number: int, z_height: float) -> Tuple[float, float, float]:
    """Move to specific cell position in a specific row (local cell numbering 1-6)"""
    # Find the BASE_X for this row
    base_x = None
    for row in ROWS:
        if row['row_number'] == row_number:
            base_x = row['base_x']
            break
    
    if base_x is None:
        raise ValueError(f"Invalid row number: {row_number}")
    
    x_pos = base_x
    y_pos = BASE_Y + (local_cell_number - 1) * Y_OFFSET
    global_cell = row_and_local_to_global_cell(row_number, local_cell_number)
    print(f"Moving to Cell {global_cell} (Row {row_number}, Local Cell {local_cell_number}): X={x_pos}, Y={y_pos}, Z={z_height:.3f}")
    # #region agent log
    _agent_debug_log(
        hypothesis_id="H1",
        location="run/controller.py:move_to_cell_position",
        message="Move to cell position",
        data={
            "row_number": row_number,
            "local_cell": local_cell_number,
            "global_cell": global_cell,
            "x_pos": x_pos,
            "y_pos": y_pos,
            "z_height": z_height,
        },
    )
    # #endregion agent log
    
    # Update web interface with current cell and position
    web_interface.set_current_cell(global_cell)
    web_interface.update_status(f"Moving to Cell {global_cell}")
    web_interface.update_position(x_pos, y_pos, z_height)
    
    raise_if_stop_requested()
    cnc.move_to_point_safe(x_pos, y_pos, z_height, speed=3000)
    sleep_with_stop(SETTLE_TIME)
    return x_pos, y_pos, z_height


def _pump_fill_station1(pump: PumpESP32):
    """Fill wash station 1 (runs concurrently with CNC travel).

    Uses STATION1_FILL_DURATION for the fill time.
    """
    try:
        raise_if_stop_requested()
        print("[CONCURRENT] Starting Pump P1 to fill Station 1...")
        _reliable_pump_command(pump, b"P1", "Start Pump 1 (concurrent fill)")
        sleep_with_stop(STATION1_FILL_DURATION)
        _reliable_pump_command(pump, b"SP1", "Stop Pump 1 (concurrent fill complete)")
        print("[CONCURRENT] Station 1 fill complete.")
    except KeyboardInterrupt:
        print("[CONCURRENT] Station 1 fill cancelled due to stop request.")


def _motor1_start(pump: PumpESP32):
    """Start Motor M1 (runs concurrently with CNC travel)."""
    try:
        raise_if_stop_requested()
        print("[CONCURRENT] Starting Motor M1...")
        _reliable_pump_command(pump, b"M1", "Start Motor 1 (concurrent)")
        print("[CONCURRENT] Motor M1 started.")
    except KeyboardInterrupt:
        print("[CONCURRENT] Motor M1 start cancelled due to stop request.")


def _drain_station1(pump: PumpESP32):
    """Drain wash station 1 via reverse rinse R1 (runs concurrently with CNC travel to Station 2).

    Uses STATION1_DRAIN_DURATION for the drain time.
    """
    try:
        raise_if_stop_requested()
        print("[CONCURRENT] Starting reverse rinse R1 to drain Station 1...")
        _reliable_pump_command(pump, b"R1", "Start Reverse Rinse 1 (concurrent drain)")
        sleep_with_stop(STATION1_DRAIN_DURATION)
        _reliable_pump_command(pump, b"SR1", "Stop Reverse Rinse 1 (concurrent drain complete)")
        print("[CONCURRENT] Station 1 drain complete.")
    except KeyboardInterrupt:
        print("[CONCURRENT] Station 1 drain cancelled due to stop request.")


def _overrange_torque_percent(data: Optional[Dict]) -> Optional[float]:
    """Numeric torque above full scale, or None when the packet is not an overload."""
    if not isinstance(data, dict):
        return None
    try:
        torque = float(data.get("torque_percent"))
    except (TypeError, ValueError):
        return None
    if torque > 100.0:
        return torque
    return None


def _read_valid_torque_packet(
    client: ViscometerClient,
    *,
    max_attempts: int = 1,
    retry_delay_s: float = CALIBRATION_READ_RETRY_DELAY_S,
    accept_overrange: bool = False,
) -> Optional[Dict]:
    """Read viscometer data; retry within a single sample slot when max_attempts > 1.

    Discovery probes pass accept_overrange so a torque above 100% is returned as a
    number. A missing packet still returns None.
    """
    attempts = max(1, int(max_attempts))
    for attempt in range(1, attempts + 1):
        raise_if_stop_requested()
        try:
            data = client.read_single(timeout=TORQUE_READ_TIMEOUT)
            if data and data.get("torque_valid") and data.get("torque_percent") is not None:
                return data
            overrange = _overrange_torque_percent(data) if accept_overrange else None
            if overrange is not None:
                print(f"      Over-range torque read: {overrange:.2f}%")
                return data
            if attempt == 1:
                torque_valid = data.get("torque_valid") if data else None
                torque_percent = data.get("torque_percent") if data else None
                print(
                    f"      Invalid torque read: valid={torque_valid}, "
                    f"value={torque_percent}"
                )
        except Exception as e:
            if attempt == 1:
                print(f"      Torque read error: {e}")
        if attempt < attempts:
            sleep_with_stop(retry_delay_s)
    return None


_characterization_manager: Optional[CharacterizationManager] = None
_hit_point_applied_cells: Set[int] = set()


def _characterization_is_enabled() -> bool:
    return characterization_enabled(CHARACTERIZATION_MODE)


def _init_characterization_manager() -> CharacterizationManager:
    global _characterization_manager, _hit_point_applied_cells
    _hit_point_applied_cells = set()
    _characterization_manager = CharacterizationManager(
        torque_floor_pct=LOW_TORQUE_LIQUID_CONTACT_THRESHOLD_PCT,
    )
    return _characterization_manager


def _get_characterization_manager() -> CharacterizationManager:
    global _characterization_manager
    if _characterization_manager is None:
        return _init_characterization_manager()
    return _characterization_manager


def _reset_characterization_manager() -> None:
    global _characterization_manager, _hit_point_applied_cells
    if _characterization_manager is not None:
        _characterization_manager.reset_all()
    _characterization_manager = None
    _hit_point_applied_cells = set()


def _emit_characterization_events(events: List[Dict]) -> None:
    for event in events:
        try:
            web_interface.emit_characterization(event)
        except AttributeError:
            print(f"  [characterization] {event.get('type')} cell={event.get('cell_id')}")
        except Exception as exc:
            print(f"  Warning: characterization emit failed: {exc}")


def _characterization_ingest_point(
    cell_id: int,
    h_mm: float,
    rpm: float,
    torque_pct: float,
    *,
    timestamp: Optional[float] = None,
) -> None:
    if not _characterization_is_enabled():
        return
    try:
        mgr = _get_characterization_manager()
        events = mgr.ingest_point(cell_id, h_mm, rpm, torque_pct, timestamp=timestamp)
        _emit_characterization_events(events)
    except Exception as exc:
        print(f"  Warning: characterization failed (cell {cell_id}): {exc}")


def _characterization_on_z_slice(cell_id: int, z_mm: float) -> None:
    if not _characterization_is_enabled():
        return
    try:
        mgr = _get_characterization_manager()
        events = mgr.on_z_slice_complete(cell_id, z_mm)
        _emit_characterization_events(events)
    except Exception as exc:
        print(f"  Warning: characterization failed (cell {cell_id}): {exc}")


def _characterization_apply_hit_point(cell_id: int, hit_z: Optional[float]) -> None:
    global _hit_point_applied_cells
    if not _characterization_is_enabled() or hit_z is None:
        return
    cid = int(cell_id)
    if cid in _hit_point_applied_cells:
        return
    _hit_point_applied_cells.add(cid)
    try:
        mgr = _get_characterization_manager()
        events = mgr.set_hit_point_z(cid, hit_z)
        _emit_characterization_events(events)
    except Exception as exc:
        print(f"  Warning: characterization failed (cell {cell_id}): {exc}")


def run_characterization_for_cell(
    cell_id: int,
    *,
    is_partial: bool = False,
) -> None:
    """Finalize incremental characterization."""
    global CELL_VISCOSITY_RESULTS

    if not _characterization_is_enabled():
        return

    try:
        mgr = _get_characterization_manager()
        events = mgr.finalize_cell(int(cell_id), is_partial=is_partial)
        _emit_characterization_events(events)

        session = mgr.get_session(int(cell_id))
        if session is not None:
            CELL_VISCOSITY_RESULTS[int(cell_id)] = session.snapshot()

        summary_evt = next((e for e in events if e.get("type") == "summary"), None)
        if summary_evt and summary_evt.get("success"):
            print(
                f"  Characterization Cell {cell_id}: {summary_evt.get('regime')} "
                f"n_idx={summary_evt.get('n_idx')} "
                f"K_Pas_n={summary_evt.get('K_Pas_n')} "
                f"K_stress={summary_evt.get('K_stress')}"
            )
    except Exception as exc:
        print(f"  Warning: characterization failed (cell {cell_id}): {exc}")


def _publish_torque_sample_to_web(
    z_height: float,
    rpm: float,
    torque_percent: float,
    elapsed_since_start: float,
    *,
    emit_measurement_point: bool,
    sample_count: int = 1,
) -> None:
    """Broadcast live torque and a measurement point to the web UI (Z vs drag live chart)."""
    web_interface.update_live_torque(
        torque_percent=torque_percent,
        rpm=rpm,
        elapsed=elapsed_since_start,
    )
    if not emit_measurement_point:
        return
    rotational_drag = abs(torque_percent) / rpm if rpm > 0 else 0.0
    web_interface.add_measurement_point(
        height=z_height,
        rotational_drag=rotational_drag,
        rpm=rpm,
        cell_id=web_interface.current_cell,
        elapsed_time=elapsed_since_start,
        sample_count=sample_count,
    )
    cell_id = web_interface.current_cell
    if cell_id is not None and _characterization_is_enabled():
        _characterization_ingest_point(
            int(cell_id),
            float(z_height),
            float(rpm),
            abs(float(torque_percent)),
            timestamp=time.time(),
        )


def wait_for_torque_relaxation(
    client: ViscometerClient,
    *,
    target_pct: float = DISCOVERY_DUCK_RECOVERY_TARGET_PCT,
    timeout_s: float = DISCOVERY_DUCK_RECOVERY_TIMEOUT_S,
    plateau_rate_pct_s: float = DISCOVERY_DUCK_RECOVERY_PLATEAU_RATE,
    poll_interval_s: float = 0.5,
    min_plateau_time_s: float = 12.0,
    plateau_window_s: float = 10.0,
    cell_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Pause spindle and monitor decaying torque until it falls below target_pct.

    Provides three safeguards:
      1. Target torque floor: exits as soon as torque < target_pct (default: 10%).
      2. Plateau detection: exits if rate of drop |dτ/dt| <= plateau_rate_pct_s over plateau_window_s.
      3. Safety timeout: guarantees the run resumes within timeout_s (default: 90s).
      Plus emergency abort handling via raise_if_stop_requested().
    """
    client.safe_stop(reason="duck recovery", soft=True)
    web_interface.set_current_rpm(0.0)

    start_time = time.time()
    recent_samples: List[Tuple[float, float]] = []  # (elapsed_s, torque_pct)
    last_ui_update = 0.0

    def _emit_ui(active: bool, tp: float, elapsed: float, msg: str, reason: Optional[str] = None):
        if hasattr(web_interface, "emit_recovery_update"):
            try:
                web_interface.emit_recovery_update({
                    "active": active,
                    "cell_id": cell_id,
                    "current_torque": round(float(tp), 2),
                    "target_pct": round(float(target_pct), 1),
                    "timeout_s": round(float(timeout_s), 0),
                    "elapsed_s": round(float(elapsed), 1),
                    "message": msg,
                    "reason": reason,
                })
            except Exception:
                pass
        web_interface.update_status(msg)
        web_interface.update_live_torque(torque_percent=tp, rpm=0.0, elapsed=elapsed)

    init_msg = (
        f"Post-overrange recovery: spindle paused, waiting for torque to relax (< {target_pct:.0f}%)"
    )
    print(f"      [RECOVERY START] {init_msg} (timeout {timeout_s:.0f}s, target < {target_pct:.1f}%)")
    _emit_ui(True, 0.0, 0.0, init_msg)

    final_tp = 0.0
    final_reason = "timeout"

    try:
        while True:
            raise_if_stop_requested()
            elapsed = max(0.0, time.time() - start_time)

            if elapsed >= timeout_s:
                final_reason = "timeout"
                break

            data = _read_valid_torque_packet(
                client,
                max_attempts=1,
                retry_delay_s=CALIBRATION_READ_RETRY_DELAY_S,
                accept_overrange=True,
            )

            if data and data.get("torque_percent") is not None:
                try:
                    tp = float(data["torque_percent"])
                    final_tp = tp
                    recent_samples.append((elapsed, tp))

                    if time.time() - last_ui_update >= 1.0:
                        last_ui_update = time.time()
                        status_msg = (
                            f"Post-overrange recovery: waiting for torque to relax (< {target_pct:.0f}%) "
                            f"— currently {tp:.1f}% ({elapsed:.0f}s/{timeout_s:.0f}s)"
                        )
                        _emit_ui(True, tp, elapsed, status_msg)
                        print(f"      [RECOVERY] {elapsed:.1f}s: torque={tp:.2f}% (target < {target_pct:.1f}%)")

                    # Safeguard 1: Target reached
                    if tp < target_pct:
                        final_reason = "target_reached"
                        print(f"      [RECOVERY SUCCESS] Torque relaxed to {tp:.2f}% (< {target_pct:.1f}%) in {elapsed:.1f}s")
                        break

                    # Safeguard 2: Plateau rate-of-change check
                    if elapsed >= min_plateau_time_s:
                        window = [(t, v) for t, v in recent_samples if t >= elapsed - plateau_window_s]
                        if len(window) >= 5:
                            dt = window[-1][0] - window[0][0]
                            if dt >= 5.0:
                                dv = window[-1][1] - window[0][1]
                                rate = abs(dv / dt)
                                if rate <= plateau_rate_pct_s:
                                    final_reason = "plateau"
                                    print(
                                        f"      [RECOVERY PLATEAU] Torque leveled off at {tp:.2f}% "
                                        f"(|dτ/dt|={rate:.4f}%/s <= {plateau_rate_pct_s}%/s over {dt:.1f}s)"
                                    )
                                    break
                except (ValueError, TypeError):
                    pass

            sleep_with_stop(poll_interval_s)
    finally:
        total_elapsed = max(0.0, time.time() - start_time)
        if final_reason == "timeout":
            print(f"      [RECOVERY TIMEOUT] Reached safety timeout of {timeout_s:.0f}s (final torque: {final_tp:.1f}%)")
            end_msg = f"Recovery safety timeout reached ({timeout_s:.0f}s) — proceeding with probe"
        elif final_reason == "plateau":
            end_msg = f"Recovery complete: torque plateaued at {final_tp:.1f}% — proceeding"
        else:
            end_msg = f"Recovery complete: torque relaxed to {final_tp:.1f}% (< {target_pct:.0f}%)"

        _emit_ui(False, final_tp, total_elapsed, end_msg, reason=final_reason)
        sleep_with_stop(INTER_RPM_PAUSE)

    return {
        "success": final_reason in ("target_reached", "plateau"),
        "reason": final_reason,
        "final_torque": final_tp,
        "elapsed_s": total_elapsed,
    }


def measure_torque_at_rpm(
    client: ViscometerClient,
    rpm: float,
    z_height: float,
    hunting_first_contact_min_pct: Optional[float] = None,
    read_retries_per_slot: int = 1,
    duck_above_pct_on_first_sample: Optional[float] = None,
    accept_overrange: bool = False,
    settle_drift_threshold: Optional[float] = None,
    settle_min_time_s: Optional[float] = None,
    settle_persistence: int = 1,
    settle_abs_noise_floor: float = 0.0,
) -> Optional[List[Dict]]:
    """Measure torque at a specific RPM, returning all individual measurements with timestamps.

    Recorded samples (and live web points) occur only on a fixed grid every ``SAMPLE_INTERVAL``
    seconds from the start of the measurement window (after dwell)—no off-grid immediate read.

    ``read_retries_per_slot``: viscometer read attempts per scheduled sample slot (calibration
    runs typically pass 3; regular runs use the default of 1).

    If ``hunting_first_contact_min_pct`` is set (liquid-contact hunt at first Z after spindle starts):
    on the **first** recorded sample, if torque is **strictly less than** that threshold, sampling
    stops immediately. Otherwise the full ``MEASUREMENT_DURATION`` collection proceeds.
    Smart early exit is disabled until this gate is resolved.

    If ``duck_above_pct_on_first_sample`` is set (Discovery probe ceiling), on the **first**
    recorded sample, if torque is **greater than or equal to** that threshold, sampling stops
    immediately after recording that point. With Smart Early Exit on, a discovery probe also
    stops once a full sample window is in and its mean is still under that ceiling.

    Discovery settle extras (optional): ``settle_drift_threshold`` (relative |Δ|/mean),
    ``settle_min_time_s`` before early exit is allowed, ``settle_persistence`` consecutive
    passing windows, and ``settle_abs_noise_floor`` for a low-signal CV floor. Regular
    Z-scan callers omit these and keep CV-only early exit.
    """
    try:
        # Set spindle speed
        client.set_speed(rpm)
        web_interface.set_current_rpm(rpm)
        web_interface.update_status(f"Measuring at {format_rpm(rpm)} RPM")
        sleep_with_stop(DWELL_SECONDS)  # Allow spindle to settle at new RPM
        
        # Collect torque measurements over duration
        measurements = []
        recent_torques = []
        start_time = time.time()
        measurement_start_time = time.time()
        # Recorded samples and live plots: fixed grid at SAMPLE_INTERVAL (first slot = 1 * interval).
        sample_index = 1
        next_sample_time = measurement_start_time + sample_index * SAMPLE_INTERVAL
        hunt_contact_confirmed = False
        smart_exit_fired = False
        duck_fired = False
        settle_pass_streak = 0
        persistence_needed = max(1, int(settle_persistence))
        duration_cap_s = float(MEASUREMENT_DURATION)

        while time.time() - start_time < MEASUREMENT_DURATION:
            raise_if_stop_requested()
            current_time = time.time()
            
            if current_time >= next_sample_time:
                try:
                    data = _read_valid_torque_packet(
                        client,
                        max_attempts=read_retries_per_slot,
                        retry_delay_s=CALIBRATION_READ_RETRY_DELAY_S,
                        accept_overrange=accept_overrange,
                    )
                    if data:
                        tp = float(data["torque_percent"])
                        elapsed_since_start = current_time - measurement_start_time
                        liquid_hunt_stop = False
                        if (
                            hunting_first_contact_min_pct is not None
                            and not hunt_contact_confirmed
                        ):
                            if tp < hunting_first_contact_min_pct:
                                liquid_hunt_stop = True
                            else:
                                hunt_contact_confirmed = True
                        if liquid_hunt_stop:
                            print(
                                f"      [LIQUID CONTACT] Sample at {elapsed_since_start:.2f}s "
                                f"{tp:.2f}% < {hunting_first_contact_min_pct:.2f}% — "
                                "skipping this RPM at this Z (try next RPM)"
                            )
                            _publish_torque_sample_to_web(
                                z_height,
                                rpm,
                                tp,
                                elapsed_since_start,
                                emit_measurement_point=True,
                                sample_count=1,
                            )
                            break
                        if (
                            duck_above_pct_on_first_sample is not None
                            and tp >= duck_above_pct_on_first_sample
                        ):
                            duck_fired = True
                            measurement = {
                                "timestamp": current_time,
                                "elapsed_time": elapsed_since_start,
                                "torque_percent": tp,
                                "rpm": rpm,
                            }
                            measurements.append(measurement)
                            _publish_torque_sample_to_web(
                                z_height,
                                rpm,
                                tp,
                                elapsed_since_start,
                                emit_measurement_point=True,
                                sample_count=1,
                            )
                            print(
                                f"      [DISCOVERY DUCK] Sample at {elapsed_since_start:.2f}s "
                                f"{tp:.2f}% >= {duck_above_pct_on_first_sample:.2f}% — "
                                "stopping probe"
                            )
                            break
                        measurement = {
                            "timestamp": current_time,
                            "elapsed_time": elapsed_since_start,
                            "torque_percent": tp,
                            "rpm": rpm
                        }
                        measurements.append(measurement)
                        recent_torques.append(tp)
                        recent_torques = recent_torques[-SMART_WINDOW_SIZE:]
                        _publish_torque_sample_to_web(
                            z_height,
                            rpm,
                            tp,
                            elapsed_since_start,
                            emit_measurement_point=True,
                            sample_count=1,
                        )
                        hunting_unresolved = (
                            hunting_first_contact_min_pct is not None and not hunt_contact_confirmed
                        )
                        if SMART_EARLY_EXIT_ENABLED and not hunting_unresolved:
                            elapsed_for_settle = current_time - measurement_start_time
                            min_time_ok = (
                                settle_min_time_s is None
                                or elapsed_for_settle >= float(settle_min_time_s)
                            )
                            if min_time_ok and sample_window_should_stop(
                                recent_torques,
                                window_size=SMART_WINDOW_SIZE,
                                cv_threshold=SMART_CV_THRESHOLD,
                                duck_ceiling_pct=duck_above_pct_on_first_sample,
                                drift_threshold=settle_drift_threshold,
                                abs_noise_floor=float(settle_abs_noise_floor or 0.0),
                            ):
                                settle_pass_streak += 1
                                if settle_pass_streak >= persistence_needed:
                                    recent_mean = statistics.mean(recent_torques)
                                    drift_note = (
                                        f", drift < {settle_drift_threshold}"
                                        if settle_drift_threshold is not None
                                        else ""
                                    )
                                    print(
                                        f"      [SMART EXIT] Torque stabilized at CV < {SMART_CV_THRESHOLD}"
                                        f"{drift_note} "
                                        f"(mean {recent_mean:.2f}%, streak {settle_pass_streak})"
                                    )
                                    smart_exit_fired = True
                                    break
                            else:
                                settle_pass_streak = 0
                    sample_index += 1
                    next_sample_time = measurement_start_time + sample_index * SAMPLE_INTERVAL
                except Exception as e:
                    print(f"      Measurement error at RPM {format_rpm(rpm)}: {e}")
                    sample_index += 1
                    next_sample_time = measurement_start_time + sample_index * SAMPLE_INTERVAL
            
            sleep_with_stop(0.1)

        wall_elapsed = max(0.0, time.time() - measurement_start_time)
        n_samples = len(measurements)
        censored = bool(n_samples > 0 and not smart_exit_fired and wall_elapsed >= max(0.0, duration_cap_s - 0.5))
        try:
            cell_id = getattr(web_interface, "current_cell", None)
            if cell_id is not None and hasattr(web_interface, "record_timing_window"):
                web_interface.record_timing_window(
                    int(cell_id),
                    {
                        "rpm": float(rpm),
                        "z": float(z_height),
                        "n_samples": int(n_samples),
                        "elapsed_s": float(wall_elapsed),
                        "duration_cap_s": float(duration_cap_s),
                        "smart_exit": bool(smart_exit_fired),
                        "censored": bool(censored),
                    },
                )
        except Exception as timing_exc:
            print(f"      Warning: timing window log failed: {timing_exc}")
        
        # Stop spindle after measurement
        client.safe_stop(reason=f"RPM {format_rpm(rpm)} done", soft=True)
        web_interface.set_current_rpm(0)

        # Post-overrange recovery check for discovery probes
        needs_recovery = False
        if duck_above_pct_on_first_sample is not None and DISCOVERY_DUCK_RECOVERY_ENABLED:
            if duck_fired:
                needs_recovery = True
            elif measurements:
                max_tp = max(float(m.get("torque_percent", 0.0) or 0.0) for m in measurements)
                if max_tp >= duck_above_pct_on_first_sample:
                    needs_recovery = True

        if needs_recovery:
            wait_for_torque_relaxation(
                client,
                target_pct=DISCOVERY_DUCK_RECOVERY_TARGET_PCT,
                timeout_s=DISCOVERY_DUCK_RECOVERY_TIMEOUT_S,
                plateau_rate_pct_s=DISCOVERY_DUCK_RECOVERY_PLATEAU_RATE,
                cell_id=getattr(web_interface, "current_cell", None),
            )
        else:
            sleep_with_stop(INTER_RPM_PAUSE)
        
        # Report measurement summary
        if measurements:
            torque_values = [m["torque_percent"] for m in measurements]
            avg_torque = sum(torque_values) / len(torque_values)
            min_torque = min(torque_values)
            max_torque = max(torque_values)
            print(f"      RPM {format_rpm(rpm)}: {len(measurements)} samples, Avg: {avg_torque:.2f}%, Range: {min_torque:.2f}% to {max_torque:.2f}%")
            return measurements
        else:
            print(f"      RPM {format_rpm(rpm)}: No valid measurements collected")
            return None
            
    except Exception as e:
        print(f"      Error measuring torque at RPM {format_rpm(rpm)}: {e}")
        client.safe_stop(reason=f"RPM {format_rpm(rpm)} error", soft=True)
        try:
            web_interface.set_current_rpm(0)
        except Exception:
            pass
        return None

def _torque_should_drop_rpm(measurements: Optional[List[Dict]]) -> Tuple[bool, str]:
    """Return whether an RPM should be dropped from future Z-heights after this measurement."""
    if measurements is None:
        return True, "invalid torque (high resistance)"
    if not measurements:
        return True, "no valid measurements"
    max_torque = max(abs(m["torque_percent"]) for m in measurements)
    if max_torque >= TORQUE_BREAK_THRESHOLD:
        return (
            True,
            f"max torque {max_torque:.2f}% >= threshold {TORQUE_BREAK_THRESHOLD:.2f}%",
        )
    return False, ""


def _rpm_liquid_contact_established(
    measurements: Optional[List[Dict]],
    threshold_pct: float,
) -> bool:
    """True if a sample at elapsed >= SAMPLE_INTERVAL met the torque floor."""
    if not measurements:
        return False
    for row in measurements:
        try:
            elapsed = float(row.get("elapsed_time", 0))
            torque = float(row.get("torque_percent", 0))
        except (TypeError, ValueError):
            continue
        if elapsed >= SAMPLE_INTERVAL and torque >= threshold_pct:
            return True
    return False


_RPM_DATA_META_KEYS = frozenset({
    "_metrics",
    "_liquid_skipped_z",
    "_liquid_skip_torque_label",
    "_liquid_skip_probe_at_z",
})


def _mark_rpm_torque_dropped(
    rpm: float,
    dropped_torque_rpms: Set[float],
    cell_rpms: List[float],
    global_cell: int,
    reason: str,
) -> None:
    if rpm in dropped_torque_rpms:
        return
    dropped_torque_rpms.add(rpm)
    print(f"      [RPM DROPPED] RPM {format_rpm(rpm)}: {reason} — excluded from future Z-heights")
    web_interface.emit_rpm_torque_status(global_cell, cell_rpms, dropped_torque_rpms)


def test_dynamic_analysis_at_z(
    client: ViscometerClient,
    z_height: float,
    cell_rpms: List[float],
    *,
    global_cell: int,
    dropped_torque_rpms: Optional[Set[float]] = None,
    liquid_skip_enabled: bool = False,
    liquid_threshold_pct: float = 20.0,
) -> Tuple[Dict[float, Optional[List[Dict]]], bool, bool]:
    """Test active RPMs at a specific Z-height.

    Returns ``(rpm_torque_data, first_rpm_exceeded_threshold, z_skipped_due_to_liquid)``.
    The second value is retained for API compatibility and is always ``False`` (cells no longer
    terminate on first-RPM torque limit). Dropped RPMs are recorded in ``dropped_torque_rpms``
    for regular runs only (not calibration or recalibration).

    When liquid_skip_enabled, each RPM is probed at this Z: if the first sample at
    SAMPLE_INTERVAL is below the floor, that RPM is skipped and the next RPM is tried.

    If manual terminate is queued, finishes the RPM currently in progress, skips remaining
    RPMs at this Z, and returns so the caller can end the cell.
    """
    read_retries_per_slot = (
        CALIBRATION_READ_RETRIES_PER_SLOT if run_settings._is_calibration_like_run() else 1
    )
    dropped: Set[float] = dropped_torque_rpms if dropped_torque_rpms is not None else set()
    rpm_torque_data: Dict[float, Optional[List[Dict]]] = {}
    for r in cell_rpms:
        if r in dropped:
            rpm_torque_data[r] = None

    active_rpms = [r for r in cell_rpms if r not in dropped]
    if not active_rpms:
        print(f"    No active RPMs at Z={z_height:.3f} (all dropped)")
        return rpm_torque_data, False, False

    print(
        f"    Testing {len(active_rpms)} active RPM(s) at Z={z_height:.3f} "
        f"({len(dropped)} dropped)"
    )
    if liquid_skip_enabled:
        rpm_torque_data["_liquid_skip_probe_at_z"] = True

    for rpm_index, rpm in enumerate(active_rpms):
        if liquid_skip_enabled:
            measurements = measure_torque_at_rpm(
                client,
                rpm,
                z_height,
                hunting_first_contact_min_pct=liquid_threshold_pct,
                read_retries_per_slot=read_retries_per_slot,
            )
            if not _rpm_liquid_contact_established(measurements, liquid_threshold_pct):
                print(
                    f"      [LIQUID CONTACT] RPM {format_rpm(rpm)}: below floor after first interval "
                    f"(≥ {SAMPLE_INTERVAL:.1f}s) at Z={z_height:.3f} — skip RPM, try next"
                )
                rpm_torque_data[rpm] = None
                # Still honor manual terminate after a completed probe/skip decision.
                if web_interface.should_terminate_current_cell():
                    for remaining in active_rpms[rpm_index + 1:]:
                        rpm_torque_data.setdefault(remaining, None)
                    print(
                        f"    Manual termination queued — ending after RPM {format_rpm(rpm)} "
                        f"at Z={z_height:.3f} (remaining RPMs at this Z skipped)"
                    )
                    break
                continue
        else:
            measurements = measure_torque_at_rpm(
                client,
                rpm,
                z_height,
                read_retries_per_slot=read_retries_per_slot,
            )

        rpm_torque_data[rpm] = measurements
        should_drop, reason = _torque_should_drop_rpm(measurements)
        if should_drop and not run_settings._is_calibration_like_run():
            _mark_rpm_torque_dropped(rpm, dropped, cell_rpms, global_cell, reason)
        elif should_drop:
            print(
                f"      [CAL] RPM {format_rpm(rpm)}: would drop ({reason}) — continuing for calibration"
            )

        # Finish the current RPM, then stop the rest of this Z-height's RPM list.
        if web_interface.should_terminate_current_cell():
            for remaining in active_rpms[rpm_index + 1:]:
                rpm_torque_data.setdefault(remaining, None)
            print(
                f"    Manual termination queued — ending after RPM {format_rpm(rpm)} "
                f"at Z={z_height:.3f} (remaining RPMs at this Z skipped)"
            )
            break

    z_liquid_skipped = False
    if liquid_skip_enabled and active_rpms:
        if all(rpm_torque_data.get(r) is None for r in active_rpms):
            z_liquid_skipped = True
            tlab = _liquid_skip_torque_label(liquid_threshold_pct)
            rpm_torque_data["_liquid_skipped_z"] = True
            rpm_torque_data["_liquid_skip_torque_label"] = tlab
            print(
                f"  Z={z_height:.3f}: no RPM met liquid-contact floor "
                f"({liquid_threshold_pct:.2f}%) — hit-point logic skipped for this Z"
            )

    return rpm_torque_data, False, z_liquid_skipped

def test_cell_dynamic_z_series(
    cnc: CNC_Machine,
    client: ViscometerClient,
    global_cell: int,
    safe_z: float,
    max_z_travel: float,
    cell_rpms: List[float],
    pump: Optional[PumpESP32] = None,
    custom_starting_z: Optional[float] = None,
    skip_initial_safe_move: bool = False,
) -> Tuple[Dict[float, Dict[float, Optional[List[Dict]]]], Optional[threading.Thread]]:
    """Test dynamic analysis (multiple RPMs) across Z-gap range for one cell using global cell numbering with rotational drag feedback control
    
    Args:
        custom_starting_z: Optional custom starting Z-height for recalibration mode. If provided, overrides safe_z.
        skip_initial_safe_move: When True, first Z-step uses direct in-sample move (no retract to Z=0).
    """
    row_number, local_cell = global_cell_to_row_and_local(global_cell)
    print(f"\n{'='*60}")
    print(f"DYNAMIC ANALYSIS - CELL {global_cell} (Row {row_number}, Local Cell {local_cell})")
    print(f"Testing RPMs {[format_rpm(r) for r in cell_rpms]} across Z-gap range")
    use_row_z_limit = not (
        RECALIBRATE_INDIVIDUAL_CELLS and RECALIBRATION_IGNORE_MAX_Z_TRAVEL
    )
    effective_max_z = max_z_travel if use_row_z_limit else RECALIBRATION_ABSOLUTE_MAX_Z_TRAVEL
    z_limit_mode = "row limit" if use_row_z_limit else "global override (recalibration)"
    print(f"Safe Z: {safe_z:.3f}, Row max Z travel: {max_z_travel:.3f}")
    print(f"Effective max Z: {effective_max_z:.3f} ({z_limit_mode})")
    if custom_starting_z is not None:
        print(f"Custom Starting Z: {custom_starting_z:.3f}")
    if skip_initial_safe_move:
        print("Discovery handoff: in-sample Z-scan (no safe retract on first step)")
    print(f"Feedback Control: {'ENABLED' if FEEDBACK_CONTROL_ENABLED else 'DISABLED'}")
    print(f"{'='*60}")

    if _characterization_is_enabled():
        mgr = _get_characterization_manager()
        _emit_characterization_events(
            mgr.start_cell(
                global_cell,
                cell_rpms,
                torque_floor_pct=run_settings.effective_torque_floor(global_cell),
            )
        )
    
    # Initialize feedback controller with configuration
    feedback_controller = RotationalDragFeedbackController(
        feedback_enabled=FEEDBACK_CONTROL_ENABLED,
        min_data_points=MIN_DATA_POINTS_FOR_TREND,
        r2_drag_min=R2_DRAG_MIN,
        r2_cv_min=R2_CV_MIN,
        r2_slope_min=R2_SLOPE_MIN,
        hit_point_confidence_threshold=HIT_POINT_CONFIDENCE_THRESHOLD,
        weight_2nd_deriv_drag=WEIGHT_2ND_DERIV_DRAG,
        weight_2nd_deriv_cv=WEIGHT_2ND_DERIV_CV,
        weight_2nd_deriv_slope=WEIGHT_2ND_DERIV_SLOPE,
        weight_r2_drag=WEIGHT_R2_DRAG,
        weight_r2_cv=WEIGHT_R2_CV,
        weight_r2_slope=WEIGHT_R2_SLOPE,
        baseline_n_calibration=BASELINE_N_CALIBRATION,
        baseline_z_threshold=BASELINE_Z_THRESHOLD,
    )
    
    cell_z_rpm_data = {}
    use_liquid_z_skip = run_settings.use_liquid_z_skip()
    # Thin-sample cells use their lower discovery floor instead of the global 10%.
    cell_liquid_floor_pct = run_settings.effective_torque_floor(global_cell)
    if use_liquid_z_skip:
        print(
            f"  Liquid-contact hunt enabled (regular run): per RPM at each Z, skip RPM when first "
            f"sample at elapsed ≥ {SAMPLE_INTERVAL:.1f}s is < "
            f"{cell_liquid_floor_pct:.2f}% and try next RPM; SKIPPED rows use "
            f"{_liquid_skip_torque_label(cell_liquid_floor_pct)}"
        )
    
    # Determine starting Z: custom_starting_z > RECALIBRATE_INDIVIDUAL_CELLS > CALIBRATION_MODE > normal
    if custom_starting_z is not None:
        current_z = custom_starting_z
    elif not (CALIBRATION_MODE or RECALIBRATE_INDIVIDUAL_CELLS):
        from viscometry.calibration.store import load_calibration
        cal_cells = load_calibration().get("cells", {})
        cal_key = str(int(global_cell))
        if cal_key in cal_cells:
            rough_z = float(cal_cells[cal_key])
            current_z = rough_z + Z_START_OFFSET_MM
            print(
                f"  Calibrated Z-start: rough {rough_z:.3f} + {Z_START_OFFSET_MM:.3f} "
                f"= {current_z:.3f} mm"
            )
        else:
            current_z = get_safe_z_for_cell(global_cell, safe_z, offset=Z_START_OFFSET_MM)
    else:
        # In calibration or recalibration mode, use the provided safe_z
        current_z = safe_z
    print(f"Starting from Z-safe: {current_z:.3f}")
    if not use_row_z_limit:
        web_interface.update_status(
            f"Cell {global_cell}: recalibration ignoring row max-Z; floor Z={effective_max_z:.3f} mm"
        )

    # Require persistent confidence trigger before terminating the Z-series.
    hit_confidence_threshold = 0.80
    required_consecutive_hit_steps = 3
    consecutive_high_confidence_steps = 0
    last_clean_z: Optional[float] = None
    consecutive_fail_safe_steps = 0
    _fill_thread: Optional[threading.Thread] = None
    cell_exit_reason = "normal"
    start_wash_prefill = pump is not None

    dropped_torque_rpms: Set[float] = set()
    web_interface.emit_rpm_torque_status(global_cell, cell_rpms, dropped_torque_rpms)

    step_count = 0
    try:
        while current_z >= effective_max_z:
            raise_if_stop_requested()
            step_count += 1
            z_rounded = round(current_z, 3)
            web_interface.set_current_z(z_rounded)
            
            print(f"\nCell {global_cell} - Z-Step {step_count}: Z={z_rounded:.3f}")
            
            try:
                # Move to position
                if step_count == 1 and not skip_initial_safe_move:
                    move_to_cell_position(cnc, row_number, local_cell, current_z)
                else:
                    # Direct Z movement (no Z=0 retraction)
                    base_x = None
                    for row in ROWS:
                        if row['row_number'] == row_number:
                            base_x = row['base_x']
                            break
                    
                    x_pos = base_x
                    y_pos = BASE_Y + (local_cell - 1) * Y_OFFSET
                    if step_count == 1 and skip_initial_safe_move:
                        web_interface.set_current_cell(global_cell)
                        print(
                            f"  Discovery handoff: direct move to Z={current_z:.3f} mm "
                            f"(no retract to safe Z)"
                        )
                        web_interface.update_status(
                            f"Cell {global_cell}: in-sample Z-scan from Z={z_rounded:.3f} mm"
                        )
                    else:
                        print(f"  Moving directly to Z={current_z:.3f} (no retraction)")
                        web_interface.update_status(
                            f"Cell {global_cell} | Z-step {step_count} | Z={z_rounded:.3f} mm"
                        )
                    raise_if_stop_requested()
                    cnc.move_to_point(x_pos, y_pos, current_z, speed=Z_FEED_RATE)
                    web_interface.update_position(x_pos, y_pos, current_z)
                    sleep_with_stop(SETTLE_TIME)
                
                if len(dropped_torque_rpms) >= len(cell_rpms):
                    print(
                        f"  All RPMs dropped at Z={z_rounded:.3f}; continuing Z-series "
                        "(hit-point / fail-safe only, no spindle tests)"
                    )
                    rpm_data = {r: None for r in cell_rpms}
                    rpm_data["_metrics"] = {}
                    cell_z_rpm_data[z_rounded] = rpm_data
                    current_z += Z_STEP_SIZE
                    continue

                # Test active RPMs at this Z-height
                rpm_data, _first_rpm_exceeded, z_liquid_skipped = test_dynamic_analysis_at_z(
                    client,
                    z_rounded,
                    cell_rpms,
                    global_cell=global_cell,
                    dropped_torque_rpms=dropped_torque_rpms,
                    liquid_skip_enabled=use_liquid_z_skip,
                    liquid_threshold_pct=cell_liquid_floor_pct,
                )
                cell_z_rpm_data[z_rounded] = rpm_data

                if z_liquid_skipped:
                    tlab = _liquid_skip_torque_label(cell_liquid_floor_pct)
                    rpm_data["_liquid_skipped_z"] = True
                    rpm_data["_liquid_skip_torque_label"] = tlab
                    rpm_data["_metrics"] = {}
                    print(
                        f"  Z={z_rounded:.3f}: no liquid contact (post-interval sample below "
                        f"{cell_liquid_floor_pct:.2f}%) — hit-point logic skipped for this Z"
                    )
                    current_z += Z_STEP_SIZE
                    continue

                # Add measurements to feedback controller for rotational drag analysis
                # Always calculate and store metrics for consistent CSV output
                metrics_data = {}
                
                if FEEDBACK_CONTROL_ENABLED and rpm_data:
                    print(f"  Rotational Drag Analysis:")
                    rpm_data_for_feedback = {
                        k: v for k, v in rpm_data.items() if k not in _RPM_DATA_META_KEYS
                    }
                    feedback_controller.add_measurements_at_z(z_rounded, rpm_data_for_feedback)
                    
                    fail_safe_floor = HIT_POINT_CONFIDENCE_THRESHOLD * 0.75

                    # Extract and store metrics for each RPM at this Z-level
                    for rpm in cell_rpms:
                        if rpm in rpm_data and rpm_data[rpm] is not None:
                            trend_analysis = feedback_controller.analyze_trend_for_rpm(rpm)
                            if trend_analysis['valid']:
                                rpm_confidence = float(trend_analysis.get('hit_confidence', 0.0) or 0.0)
                                rpm_fail_safe_active = rpm_confidence >= fail_safe_floor
                                web_interface.emit_feedback_metrics(
                                    rpm=rpm,
                                    second_derivative_drag=trend_analysis.get('second_derivative_drag'),
                                    second_derivative_cv=trend_analysis.get('second_derivative_cv'),
                                    second_derivative_slope=trend_analysis.get('second_derivative_slope'),
                                    trend_r_squared=trend_analysis.get('trend_r_squared'),
                                    moving_r2_cv=trend_analysis.get('moving_r2_cv'),
                                    moving_r2_slope=trend_analysis.get('moving_r2_slope'),
                                    hit_confidence=trend_analysis.get('hit_confidence'),
                                    hit_detected=trend_analysis.get('hit_detected', False),
                                    fail_safe_active=rpm_fail_safe_active,
                                    drag_sd2_calibrated=trend_analysis.get('drag_sd2_calibrated', False),
                                    cv_sd2_calibrated=trend_analysis.get('cv_sd2_calibrated', False),
                                    slope_sd2_calibrated=trend_analysis.get('slope_sd2_calibrated', False),
                                )
                                hit_reasons = trend_analysis.get('hit_reasons', [])
                                hit_reason_set = set(hit_reasons)
                                metrics_data[rpm] = {
                                    'CV': trend_analysis.get('moving_r2_cv', 0.0) if trend_analysis.get('moving_r2_cv') is not None else 0.0,
                                    'R2': trend_analysis.get('trend_r_squared', 0.0),
                                    'Trend_Slope': trend_analysis.get('trend_slope', 0.0),
                                    'Second_derivative': trend_analysis.get('second_derivative_drag', 0.0) if trend_analysis.get('second_derivative_drag') is not None else 0.0,
                                    'Second_derivative_drag': trend_analysis.get('second_derivative_drag', 0.0) if trend_analysis.get('second_derivative_drag') is not None else 0.0,
                                    'Second_derivative_cv': trend_analysis.get('second_derivative_cv', 0.0) if trend_analysis.get('second_derivative_cv') is not None else 0.0,
                                    'Second_derivative_slope': trend_analysis.get('second_derivative_slope', 0.0) if trend_analysis.get('second_derivative_slope') is not None else 0.0,
                                    'R2_drag': trend_analysis.get('trend_r_squared', 0.0),
                                    'R2_cv': trend_analysis.get('moving_r2_cv', 0.0) if trend_analysis.get('moving_r2_cv') is not None else 0.0,
                                    'R2_slope': trend_analysis.get('moving_r2_slope', 0.0) if trend_analysis.get('moving_r2_slope') is not None else 0.0,
                                    'Hit_2nd_Deriv_Drag': any(reason.startswith('hit_2nd_deriv_drag') for reason in hit_reason_set),
                                    'Hit_2nd_Deriv_CV': any(reason.startswith('hit_2nd_deriv_cv') for reason in hit_reason_set),
                                    'Hit_2nd_Deriv_Slope': any(reason.startswith('hit_2nd_deriv_slope') for reason in hit_reason_set),
                                    'Hit_R2_Drag': any(reason.startswith('hit_r2_drag') for reason in hit_reason_set),
                                    'Hit_R2_CV': any(reason.startswith('hit_r2_cv') for reason in hit_reason_set),
                                    'Hit_R2_Slope': any(reason.startswith('hit_r2_slope') for reason in hit_reason_set),
                                    'Hit_Point_Confidence': trend_analysis.get('hit_confidence', 0.0),
                                    'Hit_Detected': bool(trend_analysis.get('hit_detected', False)),
                                    'Hit_Reasons': '; '.join(hit_reasons)
                                }
                            else:
                                web_interface.emit_feedback_metrics(
                                    rpm=rpm,
                                    second_derivative_drag=None,
                                    second_derivative_cv=None,
                                    second_derivative_slope=None,
                                    trend_r_squared=None,
                                    moving_r2_cv=None,
                                    moving_r2_slope=None,
                                    hit_confidence=0.0,
                                    hit_detected=False,
                                    fail_safe_active=False,
                                    drag_sd2_calibrated=False,
                                    cv_sd2_calibrated=False,
                                    slope_sd2_calibrated=False,
                                )
                                # Default values for invalid trend analysis
                                metrics_data[rpm] = {
                                    'CV': 0.0,
                                    'R2': 0.0,
                                    'Second_derivative': 0.0,
                                    'Trend_Slope': 0.0,
                                    'Second_derivative_drag': 0.0,
                                    'Second_derivative_cv': 0.0,
                                    'Second_derivative_slope': 0.0,
                                    'R2_drag': 0.0,
                                    'R2_cv': 0.0,
                                    'R2_slope': 0.0,
                                    'Hit_2nd_Deriv_Drag': False,
                                    'Hit_2nd_Deriv_CV': False,
                                    'Hit_2nd_Deriv_Slope': False,
                                    'Hit_R2_Drag': False,
                                    'Hit_R2_CV': False,
                                    'Hit_R2_Slope': False,
                                    'Hit_Point_Confidence': 0.0,
                                    'Hit_Detected': False,
                                    'Hit_Reasons': trend_analysis.get('reason', 'invalid_trend')
                                }
                        else:
                            # Default values when no measurements available
                            web_interface.emit_feedback_metrics(
                                rpm=rpm,
                                second_derivative_drag=None,
                                second_derivative_cv=None,
                                second_derivative_slope=None,
                                trend_r_squared=None,
                                moving_r2_cv=None,
                                moving_r2_slope=None,
                                hit_confidence=0.0,
                                hit_detected=False,
                                fail_safe_active=False,
                                drag_sd2_calibrated=False,
                                cv_sd2_calibrated=False,
                                slope_sd2_calibrated=False,
                            )
                            metrics_data[rpm] = {
                                'CV': 0.0,
                                'R2': 0.0,
                                'Second_derivative': 0.0,
                                'Trend_Slope': 0.0,
                                'Second_derivative_drag': 0.0,
                                'Second_derivative_cv': 0.0,
                                'Second_derivative_slope': 0.0,
                                'R2_drag': 0.0,
                                'R2_cv': 0.0,
                                'R2_slope': 0.0,
                                'Hit_2nd_Deriv_Drag': False,
                                'Hit_2nd_Deriv_CV': False,
                                'Hit_2nd_Deriv_Slope': False,
                                'Hit_R2_Drag': False,
                                'Hit_R2_CV': False,
                                'Hit_R2_Slope': False,
                                'Hit_Point_Confidence': 0.0,
                                'Hit_Detected': False,
                                'Hit_Reasons': 'no_measurements'
                            }

                    cell_z_rpm_data[z_rounded]['_metrics'] = metrics_data
                    hitpoint_z = extract_hitpoint(cell_z_rpm_data)
                    if hitpoint_z is not None:
                        feedback_controller.hit_point_z = hitpoint_z

                    feedback_controller.evaluate_hit_point_detection(cell_rpms)

                    # Persistent trigger: require confidence >= 0.80 for 3 consecutive Z-steps.
                    z_level_max_confidence = max(
                        (rpm_metrics.get('Hit_Point_Confidence', 0.0) for rpm_metrics in metrics_data.values()),
                        default=0.0,
                    )

                    if z_level_max_confidence >= hit_confidence_threshold:
                        consecutive_high_confidence_steps += 1
                        print(
                            f"  High-confidence streak: {consecutive_high_confidence_steps}/{required_consecutive_hit_steps} "
                            f"(max confidence={z_level_max_confidence:.2f})"
                        )
                        if VOTE_HIT_ENABLED:
                            vote_hit = vote_stop_hit(
                                consecutive_high_confidence_steps,
                                last_clean_z,
                                measured_hit_flags(metrics_data),
                            )
                            if vote_hit is not None:
                                feedback_controller.hit_point_z = vote_hit
                                print(
                                    f"  *** VOTE HIT: half of the measured speeds agreed on step "
                                    f"{consecutive_high_confidence_steps}. Hit stays the last clean height "
                                    f"Z={vote_hit:.3f} ***"
                                )
                                web_interface.update_status(
                                    f"Cell {global_cell} stopped on a speed vote — hit Z={vote_hit:.3f}"
                                )
                                cell_exit_reason = "vote_hit"
                                _characterization_apply_hit_point(global_cell, vote_hit)
                                break
                    else:
                        if consecutive_high_confidence_steps > 0:
                            print(
                                f"  High-confidence streak reset at Z={z_rounded:.3f} "
                                f"(max confidence={z_level_max_confidence:.2f})"
                            )
                        consecutive_high_confidence_steps = 0
                        last_clean_z = z_rounded

                    if consecutive_high_confidence_steps >= required_consecutive_hit_steps:
                        print(f"  *** FEEDBACK CONTROLLER: PERSISTENT HIT TRIGGER DETECTED ***")
                        summary = feedback_controller.get_summary()
                        if summary.get('hit_point_z') is not None:
                            print(f"  Estimated hit Z: {summary['hit_point_z']:.3f}")
                        print(f"  Detection confidence: {summary.get('hit_point_confidence', z_level_max_confidence):.2f}")
                        print(
                            f"  Terminating Cell {global_cell} after "
                            f"{required_consecutive_hit_steps} consecutive high-confidence Z-steps"
                        )
                        # Send status update to web interface
                        hit_z_msg = f" at Z={summary['hit_point_z']:.3f}" if summary.get('hit_point_z') is not None else ""
                        web_interface.update_status(f"Cell {global_cell} terminated early - hit-point detected{hit_z_msg}")
                        # Store metrics before breaking
                        cell_exit_reason = "hit_detected"
                        _characterization_apply_hit_point(
                            global_cell,
                            summary.get("hit_point_z"),
                        )
                        break

                    # Fail-safe: sustained confidence above 75% of hit threshold (requires feedback metrics above).
                    if FAIL_SAFE_ENABLED:
                        fail_safe_floor = HIT_POINT_CONFIDENCE_THRESHOLD * 0.75
                        has_valid_fail_safe_metrics = (
                            bool(metrics_data)
                            and len(feedback_controller.z_rpm_drag_data) >= MIN_DATA_POINTS_FOR_TREND
                        )
                        if has_valid_fail_safe_metrics:
                            above_fail_safe_floor = z_level_max_confidence >= fail_safe_floor
                            if above_fail_safe_floor:
                                consecutive_fail_safe_steps += 1
                                print(
                                    f"  Fail-safe streak: {consecutive_fail_safe_steps}/{FAIL_SAFE_CONSECUTIVE_STEPS} "
                                    f"(max confidence={z_level_max_confidence:.2f} >= floor={fail_safe_floor:.2f})"
                                )
                            else:
                                if consecutive_fail_safe_steps > 0:
                                    print(
                                        f"  Fail-safe streak reset at Z={z_rounded:.3f} "
                                        f"(max confidence={z_level_max_confidence:.2f} < floor={fail_safe_floor:.2f})"
                                    )
                                consecutive_fail_safe_steps = 0

                            if consecutive_fail_safe_steps >= FAIL_SAFE_CONSECUTIVE_STEPS:
                                for rpm in metrics_data:
                                    metrics_data[rpm]['Hit_Detected'] = False
                                    metrics_data[rpm]['Hit_Reasons'] = 'fail safe, experiment terminated'
                                cell_z_rpm_data[z_rounded]['_metrics'] = metrics_data
                                web_interface.update_status(
                                    f"Cell {global_cell}: fail-safe activated after "
                                    f"{FAIL_SAFE_CONSECUTIVE_STEPS} consecutive confidence readings "
                                    f">= {fail_safe_floor:.2f} (75% of hit threshold)"
                                )
                                print(
                                    f"  *** FAIL-SAFE: terminating Cell {global_cell} after "
                                    f"{FAIL_SAFE_CONSECUTIVE_STEPS} consecutive Z-steps above 75% confidence floor ***"
                                )
                                cell_exit_reason = "fail_safe"
                                break
                else:
                    # Feedback control disabled or no data - store default metrics.
                    # Fail-safe never fires here (Hit_Point_Confidence is 0.0).
                    consecutive_high_confidence_steps = 0
                    consecutive_fail_safe_steps = 0
                    for rpm in cell_rpms:
                        metrics_data[rpm] = {
                            'CV': 0.0,
                            'R2': 0.0,
                            'Second_derivative': 0.0,
                            'Trend_Slope': 0.0,
                            'Second_derivative_drag': 0.0,
                            'Second_derivative_cv': 0.0,
                            'Second_derivative_slope': 0.0,
                            'R2_drag': 0.0,
                            'R2_cv': 0.0,
                            'R2_slope': 0.0,
                            'Hit_2nd_Deriv_Drag': False,
                            'Hit_2nd_Deriv_CV': False,
                            'Hit_2nd_Deriv_Slope': False,
                            'Hit_R2_Drag': False,
                            'Hit_R2_CV': False,
                            'Hit_R2_Slope': False,
                            'Hit_Point_Confidence': 0.0,
                            'Hit_Detected': False,
                            'Hit_Reasons': 'feedback_disabled'
                        }
                
                # Always store metrics alongside RPM data for consistent CSV structure
                cell_z_rpm_data[z_rounded]['_metrics'] = metrics_data
                if web_interface.should_terminate_current_cell():
                    web_interface.clear_terminate_current_cell_request()
                    cell_exit_reason = "manual_terminate"
                    web_interface.update_status(
                        f"Cell {global_cell}: manual termination — ended after current RPM at Z={z_rounded:.3f}"
                    )
                    print(
                        f"  *** MANUAL TERMINATION: ending Cell {global_cell} after current RPM at Z={z_rounded:.3f} ***"
                    )
                    break
                    
                print(f"  Completed Z={z_rounded:.3f}: {len([t for t in rpm_data.values() if t is not None])}/{len(cell_rpms)} successful RPM tests")
                
            except Exception as e:
                print(f"  Error testing Cell {global_cell} at Z={z_rounded:.3f}: {e}")
                # Fill with None values for all RPMs at this Z-height and add default metrics
                cell_z_rpm_data[z_rounded] = {rpm: None for rpm in cell_rpms}
                # Add default metrics for consistent CSV structure
                error_metrics_data = {}
                for rpm in cell_rpms:
                    error_metrics_data[rpm] = {
                        'CV': 0.0,
                        'R2': 0.0,
                        'Second_derivative': 0.0,
                        'Trend_Slope': 0.0,
                        'Second_derivative_drag': 0.0,
                        'Second_derivative_cv': 0.0,
                        'Second_derivative_slope': 0.0,
                        'R2_drag': 0.0,
                        'R2_cv': 0.0,
                        'R2_slope': 0.0,
                        'Hit_2nd_Deriv_Drag': False,
                        'Hit_2nd_Deriv_CV': False,
                        'Hit_2nd_Deriv_Slope': False,
                        'Hit_R2_Drag': False,
                        'Hit_R2_CV': False,
                        'Hit_R2_Slope': False,
                        'Hit_Point_Confidence': 0.0,
                        'Hit_Detected': False,
                        'Hit_Reasons': 'error'
                    }
                cell_z_rpm_data[z_rounded]['_metrics'] = error_metrics_data
            
            _characterization_on_z_slice(global_cell, z_rounded)

            # Move to next Z position
            current_z += Z_STEP_SIZE
    except KeyboardInterrupt:
        cell_exit_reason = "user_stop"
        _fill_thread, cnc_retracted_ok, cell_exit_reason = _finish_cell_measurement(
            cnc,
            client,
            pump,
            global_cell,
            cell_exit_reason,
            start_wash_prefill=False,
        )
        if FEEDBACK_CONTROL_ENABLED:
            feedback_summary = feedback_controller.get_summary()
        else:
            feedback_summary = {
                'hit_point_detected': False,
                'hit_point_z': None,
                'hit_point_confidence': None,
                'total_z_levels': len(cell_z_rpm_data),
                'feedback_enabled': False,
            }
        feedback_summary['exit_reason'] = cell_exit_reason
        feedback_summary['cnc_retracted_ok'] = cnc_retracted_ok
        print(
            f"Cell {global_cell} stopped early: "
            f"{len(cell_z_rpm_data)} Z-positions collected"
        )
        return cell_z_rpm_data, _fill_thread, feedback_summary

    _fill_thread, cnc_retracted_ok, cell_exit_reason = _finish_cell_measurement(
        cnc,
        client,
        pump,
        global_cell,
        cell_exit_reason,
        start_wash_prefill=start_wash_prefill,
    )

    # Print feedback controller summary
    if FEEDBACK_CONTROL_ENABLED:
        summary = feedback_controller.get_summary()
        print(f"\n  Feedback Controller Summary:")
        print(f"    Hit point detected: {summary['hit_point_detected']}")
        if summary['hit_point_detected']:
            print(f"    Hit Z-level: {_format_hit_point_z(summary.get('hit_point_z'))}")
            print(f"    Detection confidence: {summary['hit_point_confidence']:.2f}")
        print(f"    Total Z-levels analyzed: {summary['total_z_levels']}")
        print(f"    RPMs tested: {len(cell_rpms)}")
    
    print(f"Cell {global_cell} dynamic analysis completed: {len(cell_z_rpm_data)} Z-positions tested")
    if FEEDBACK_CONTROL_ENABLED:
        feedback_summary = feedback_controller.get_summary()
    else:
        feedback_summary = {
            'hit_point_detected': False,
            'hit_point_z': None,
            'hit_point_confidence': None,
            'total_z_levels': len(cell_z_rpm_data),
            'feedback_enabled': False,
        }
    feedback_summary['exit_reason'] = cell_exit_reason
    feedback_summary['cnc_retracted_ok'] = cnc_retracted_ok
    return cell_z_rpm_data, _fill_thread, feedback_summary


def run_predicted_viscosity_for_cell(
    cell_id: int,
    rpms: List[float],
    cell_z_rpm_data: dict,
    feedback_summary: Dict,
) -> None:
    """Fit unified rheology per RPM and cell summary after a cell completes."""
    global CELL_VISCOSITY_RESULTS

    if normalize_viscosity_prediction_mode(VISCOSITY_PREDICTION_MODE) == "off":
        return

    hit_z = extract_hitpoint(cell_z_rpm_data)
    if hit_z is not None:
        print(f"  Viscosity trim hitpoint Z: {hit_z:.3f}")

    if cell_id not in CELL_VISCOSITY_RESULTS:
        CELL_VISCOSITY_RESULTS[cell_id] = {}

    rpm_list = [float(r) for r in rpms]
    for rpm in rpm_list:
        try:
            result = predict_viscosity(
                cell_id,
                rpm,
                web_interface.measurement_data,
                torque_floor_pct=run_settings.effective_torque_floor(cell_id),
                hit_point_z=hit_z,
                viscosity_prediction_mode=VISCOSITY_PREDICTION_MODE,
            )
            CELL_VISCOSITY_RESULTS[cell_id][rpm] = result
            web_interface.emit_predicted_viscosity(cell_id, rpm, result)
            if result.get('success'):
                print(
                    f"  Predicted viscosity Cell {cell_id} @ {format_rpm(rpm)} RPM: "
                    f"{result.get('viscosity_kcp'):.3f} kCp "
                    f"(R²={result.get('R2')}, pts={result.get('n_points_used')})"
                )
            else:
                print(
                    f"  Predicted viscosity Cell {cell_id} @ {format_rpm(rpm)} RPM: failed — "
                    f"{result.get('error')}"
                )
        except Exception as e:
            print(f"  Warning: predicted viscosity failed for Cell {cell_id} RPM {format_rpm(rpm)}: {e}")

    try:
        from viscometry.rheology.viscosity import predict_cell_viscosity

        cell_results = predict_cell_viscosity(
            cell_id,
            rpm_list,
            web_interface.measurement_data,
            torque_floor_pct=run_settings.effective_torque_floor(cell_id),
            hit_point_z=hit_z,
            viscosity_prediction_mode=VISCOSITY_PREDICTION_MODE,
        )
        summary = cell_results.get(SUMMARY_KEY) or {}
        CELL_VISCOSITY_RESULTS[cell_id][SUMMARY_KEY] = summary
        web_interface.emit_predicted_viscosity_summary(cell_id, summary)
        if summary.get('success'):
            print(
                f"  Cell {cell_id} rheology summary: {summary.get('regime')} "
                f"n={summary.get('n')} η={summary.get('viscosity_kcp')} kCp"
            )
        elif summary.get('error'):
            print(f"  Cell {cell_id} rheology summary failed: {summary.get('error')}")
    except Exception as e:
        print(f"  Warning: cell rheology summary failed for Cell {cell_id}: {e}")


def _format_hit_point_z(hit_point_z: Optional[float]) -> str:
    """Format a hit-point Z value for logs without raising on missing data."""
    if hit_point_z is None:
        return "n/a"
    try:
        return f"{float(hit_point_z):.3f}"
    except (TypeError, ValueError):
        return "n/a"


def _retract_and_wash_after_in_sample_probe(
    cnc: CNC_Machine,
    client: ViscometerClient,
    pump: Optional[PumpESP32],
    global_cell: int,
    exit_reason: str,
) -> str:
    """Retract from the sample and wash before leaving a discovery cell."""
    fill_thread, retracted, reason = _finish_cell_measurement(
        cnc,
        client,
        pump,
        global_cell,
        exit_reason,
        start_wash_prefill=pump is not None,
    )
    if reason == "user_stop":
        return reason
    if pump and retracted:
        perform_washing_sequence(cnc, pump, global_cell, fill_thread=fill_thread)
    elif pump:
        print(
            f"Wash skipped for Cell {global_cell}: CNC safe retract failed "
            f"(exit_reason={reason})"
        )
        web_interface.update_status(
            f"Cell {global_cell}: wash skipped — CNC retract failed"
        )
    else:
        print(f"Warning: Pump not available, skipping washing for Cell {global_cell}")
    return reason


def _merge_discovery_landing_after_descent(
    cell_id: int,
    cell_data: Dict[float, Dict[float, Optional[List[Dict]]]],
    discovery_rpm: float,
    termination_reason: str,
) -> None:
    """Enrich discovery_results_by_cell with post-descent T_bottom, S, landing flag."""
    try:
        from viscometry.discovery.landing import merge_landing_into_discovery_result
        from viscometry.discovery.mode import load_discovery_config
        from viscometry.discovery.runner import discovery_result_to_web_payload

        cfg = load_discovery_config()
        key = str(int(cell_id))
        existing = dict(web_interface.discovery_results_by_cell.get(key) or {})
        if not existing:
            return
        merged = merge_landing_into_discovery_result(
            existing,
            cell_data,
            float(discovery_rpm),
            termination_reason,
            landing_window=cfg.landing_torque_window,
        )
        payload = discovery_result_to_web_payload(cell_id, merged)
        web_interface.record_discovery_result(cell_id, payload)
    except Exception as exc:
        print(f"  Warning: discovery landing metrics failed for Cell {cell_id}: {exc}")


def _finalize_regular_experiment_run(
    all_data: Dict,
    timestamp: str,
    mode: str,
    run_experiment_name: str,
    termination_by_cell: Dict[int, str],
    completed_cells: List[int],
    selected_cells: List[int],
    run_ended_early: bool = False,
    default_termination: str = "normal",
) -> Optional[str]:
    """Sync review state, open review modal, or auto-save when review is not needed."""
    partial_by_cell = {
        str(int(k)): is_partial_termination(v)
        for k, v in termination_by_cell.items()
    }
    if not run_ended_early:
        run_ended_early = any(partial_by_cell.values()) or len(completed_cells) < len(selected_cells)

    web_interface.sync_experiment_review_cells_from_run(
        all_data,
        termination_by_cell,
        default_termination=default_termination,
    )
    web_interface.set_experiment_review_run_context(
        all_data,
        timestamp,
        mode,
        run_experiment_name,
        termination_by_cell=termination_by_cell,
        completed_cells=completed_cells,
        partial_by_cell=partial_by_cell,
        run_ended_early=run_ended_early,
        selected_cell_count=len(selected_cells),
    )
    if web_interface.open_experiment_review_if_needed():
        if run_ended_early:
            web_interface.update_status(
                "Run ended early — review experiment data (Save or Discard each cell)"
            )
        else:
            web_interface.update_status(
                "Run finished — review experiment data (Save or Discard each cell)"
            )
        return None

    web_interface.update_status("Saving final results...")
    csv_filename = save_dynamic_analysis_data(
        all_data,
        timestamp,
        mode,
        run_experiment_name,
        termination_by_cell=termination_by_cell,
        partial=run_ended_early,
        completed_cells=completed_cells,
    )
    maybe_save_timeseries_data(
        all_data,
        timestamp,
        mode,
        run_experiment_name,
        termination_by_cell=termination_by_cell,
        partial=run_ended_early,
        completed_cells=completed_cells,
    )
    print(f"\nFINAL RESULTS SAVED TO: {csv_filename}")
    web_interface.update_status("Experiment completed successfully")
    return csv_filename




def main():
    print("="*80)
    print("MULTI-ROW DYNAMIC ANALYSIS - Z-GAP vs TORQUE at MULTIPLE RPMs")
    print("WITH ROTATIONAL DRAG FEEDBACK CONTROLLER")
    print(f"Testing RPMs: {[format_rpm(r) for r in TEST_RPMS]}")
    print(f"Total available: {len(ROWS)} rows x {NUM_CELLS} cells = {len(ROWS) * NUM_CELLS} cells")
    
    # Start web interface in background thread
    print("\nStarting web interface...")
    try:
        web_interface.start_in_thread(debug=False)
        print(f"Web interface started at http://localhost:{web_interface.port}")
        web_interface.configure_pump_connection(ESP32_PORT, ESP32_BAUD, PUMP_VIRTUAL)
        web_interface.update_status("Configure the run in the web interface, then press Start")
        web_interface.set_running_state(False)
    except Exception as e:
        print(f"Warning: Could not start web interface: {e}")
        return
    
    # Main loop to keep the web interface running and accept multiple runs
    while True:
        web_interface.consume_start_command()
        print("Waiting for Start Run command from the web interface...")
        try:
            started = web_interface.wait_for_start_command()
        except KeyboardInterrupt:
            print("Shutdown requested by user")
            break
        if not started:
            web_interface.clear_stop_request()
            web_interface.update_status("Start cancelled before run")
            print("Start cancelled before run")
            continue  # Continue waiting for next start command
        
        web_interface.clear_run_data()
        apply_runtime_settings_from_web()
        web_interface.consume_start_command()
        web_interface.update_status("Initializing hardware...")
        web_interface.set_running_state(True)
        
        # Display feedback control configuration
        print(f"\nFEEDBACK CONTROL CONFIGURATION:")
        print(f"  Enabled: {'YES' if FEEDBACK_CONTROL_ENABLED else 'NO'}")
        if FEEDBACK_CONTROL_ENABLED:
            print(f"  Min data points for trend: {MIN_DATA_POINTS_FOR_TREND}")
            print(f"  R² drag min: {R2_DRAG_MIN}")
            print(f"  R² CV min: {R2_CV_MIN}")
            print(f"  R² slope min: {R2_SLOPE_MIN}")
            print(f"  Hit point confidence threshold: {HIT_POINT_CONFIDENCE_THRESHOLD}")
        
        for row in ROWS:
            start_cell = row_and_local_to_global_cell(row['row_number'], 1)
            end_cell = row_and_local_to_global_cell(row['row_number'], 6)
            print(f"  Row {row['row_number']}: cells {start_cell}-{end_cell}, BASE_X = {row['base_x']}, Safe Z = {row['safe_z']:.3f}, Max Z = {row['max_z_travel']:.3f}")
        print("="*80)
        
        # Get selected cells based on configuration parameters
        try:
            mode, selected_cells = get_selected_cells()
            print(f"\nConfigured mode: {mode.upper()}")
            if mode == "row":
                print(f"Selected rows: {SELECTED_ROWS}")
            elif mode == "custom":
                print(f"Selected cells: {SELECTED_CELLS}")
            print(f"Testing {len(selected_cells)} cells: {selected_cells}")
        except ValueError as e:
            print(f"\nCONFIGURATION ERROR: {e}")
            print("Please check TESTING_MODE, SELECTED_ROWS, and SELECTED_CELLS parameters at the top of the file.")
            continue
        
        timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        run_experiment_name = EXPERIMENT_NAME if EXPERIMENT_NAME else f"{mode}_{timestamp}"
        
        # Initialize hardware with proper error handling
        cnc = None
        client = None
        pump = None
        
        try:
            print("Initializing CNC machine...")
            cnc = CNC_Machine(virtual=False)
            cnc.should_abort = web_interface.should_stop
            cnc.home()
            sleep_with_stop(1.0)
            print("CNC machine initialized and homed")
            web_interface.set_instrument_status(cnc=True)
        except Exception as e:
            print(f"ERROR initializing CNC machine: {e}")
            continue
    
        # Initialize ESP32 pump controller
        try:
            print("Initializing ESP32 pump controller...")
            pump = PumpESP32(port=ESP32_PORT, baud=ESP32_BAUD, virtual=PUMP_VIRTUAL)
            pump.open()
            
            # Test ESP32 communication
            print("Testing ESP32 communication...")
            if hasattr(pump, 'send_command_with_ack'):
                # Test new acknowledgment system
                test_success = pump.send_command_with_ack(b"ST", timeout=5.0, max_retries=3)
                if test_success:
                    print("✓ ESP32 communication test successful (with acknowledgment)")
                else:
                    print("⚠ ESP32 acknowledgment test failed, falling back to legacy mode")
                    # Test basic communication
                    _safe_pump_send_tag(pump, b"ST")
                    sleep_with_stop(1)
                    print("ESP32 communication initialized (legacy mode)")
            else:
                # Legacy test
                _safe_pump_send_tag(pump, b"ST")
                sleep_with_stop(1)
                print("ESP32 communication initialized (legacy mode)")
                
            print("ESP32 pump controller initialized successfully")
            web_interface.set_instrument_status(pump=True)
            
        except Exception as e:
            print(f"ERROR initializing ESP32 pump controller: {e}")
            try:
                if cnc:
                    cnc.home()
            except:
                pass
            continue
    
        # Initialize viscometer
        try:
            print("Initializing viscometer...")
            worker_path = WORKER32_DIR / "worker32.py"
            client = ViscometerClient(PYTHON32, worker_path)
            client.init(port=VISCO_PORT, baud=VISCO_BAUD, timeout=VISCO_TOUT, spindle_k=SPINDLE_K)
            print("Viscometer initialized successfully")
            
            # Test viscometer communication
            test_data = client.read_single(timeout=5.0)
            if test_data and test_data.get("torque_valid"):
                print(f"Viscometer test successful: Torque = {test_data.get('torque_percent', 0):.1f}%")
            else:
                print("WARNING: Viscometer test failed ")
            web_interface.set_instrument_status(viscometer=True)
            
        except Exception as e:
            print(f"ERROR initializing viscometer: {e}")
            try:
                if cnc:
                    cnc.home()
            except:
                pass
            continue
    
        # Data structure: all_data[global_cell] = cell_z_rpm_data
        all_data = {}
        completed_cells = []  # Track completed cells for partial saving
        termination_by_cell: Dict[int, str] = {}
        active_threads: List[threading.Thread] = []
        run_settings.CELL_VISCOSITY_RESULTS = {}
        if _characterization_is_enabled():
            _init_characterization_manager()
        
        try:
            print(f"\nStarting dynamic analysis...")
            print(f"Experiment name: {run_experiment_name}")
            print(f"Testing {len(selected_cells)} cells with {len(TEST_RPMS)} RPMs per Z-position")
        
            # Go through each selected cell
            calibration_cells: dict[int, float] = {}  # Populated during calibration runs
            run_ended_early = False
            for i, global_cell in enumerate(selected_cells):
                raise_if_stop_requested()
                _fill_thread: Optional[threading.Thread] = None
                row_number, local_cell = global_cell_to_row_and_local(global_cell)
                
                # Find row configuration
                row_config = None
                for row in ROWS:
                    if row['row_number'] == row_number:
                        row_config = row
                        break
                
                if row_config is None:
                    print(f"Error: Could not find configuration for row {row_number}")
                    continue
                    
                print(f"\n{'='*60}")
                print(f"TESTING CELL {global_cell} ({i+1}/{len(selected_cells)})")
                print(f"Row {row_number}, Local Cell {local_cell}, BASE_X = {row_config['base_x']}")
                print(f"{'='*60}")

                # Use resolved run mode (set once at run start) to avoid accidental drift in per-cell flags.
                is_calibration_like_run = mode in ("calibration", "recalibration")

                # Optional lid pickup + park before auto-zero / discovery / measure.
                lids_marked = {
                    int(cell)
                    for cell in (LIDS_ON_CELLS or [])
                    if str(cell).strip()
                }
                did_lid_pickup = False
                if (
                    not is_calibration_like_run
                    and global_cell in lids_marked
                ):
                    from viscometry.lid.run_ops import LidRunError, pickup_and_park_lid

                    raise_if_stop_requested()
                    web_interface.set_current_cell(global_cell)
                    web_interface.set_lid_phase("picking_up", global_cell)
                    try:
                        pickup_and_park_lid(
                            cnc,
                            global_cell,
                            on_status=web_interface.update_status,
                            on_position=lambda x, y, z: web_interface.update_position(x, y, z),
                        )
                        did_lid_pickup = True
                        web_interface.clear_lid_on_cell(global_cell)
                        try:
                            LIDS_ON_CELLS[:] = [
                                cell for cell in LIDS_ON_CELLS if int(cell) != int(global_cell)
                            ]
                            run_settings.LIDS_ON_CELLS = list(LIDS_ON_CELLS)
                        except Exception:
                            pass
                    except LidRunError as lid_exc:
                        print(f"  Lid error for Cell {global_cell}: {lid_exc}")
                        web_interface.update_status(
                            f"Cell {global_cell}: lid pickup/park failed — {lid_exc}"
                        )
                        termination_by_cell[global_cell] = "lid_error"
                        web_interface.set_lid_phase(None)
                        run_ended_early = True
                        break
                    except KeyboardInterrupt:
                        web_interface.set_lid_phase(None)
                        raise
                    finally:
                        if web_interface.lid_phase == "picking_up":
                            web_interface.set_lid_phase(None)
                    raise_if_stop_requested()

                # Refresh COM link after long CNC idle (lid / wash) before cell measure.
                link_reason = (
                    f"Cell {global_cell} after lid pickup"
                    if did_lid_pickup
                    else f"Cell {global_cell} before measure"
                )
                try:
                    web_interface.update_status(
                        f"Cell {global_cell}: checking viscometer link"
                    )
                    client.ensure_alive(
                        reason=link_reason,
                        # Lid pickup is long enough that proactive reopen is safest.
                        idle_reconnect_s=15.0 if did_lid_pickup else 45.0,
                    )
                except Exception as link_exc:
                    print(
                        f"Warning: Viscometer ensure_alive failed for Cell {global_cell}: "
                        f"{link_exc}"
                    )
                    web_interface.update_status(
                        f"Cell {global_cell}: viscometer link weak — attempting reconnect"
                    )

                # Auto-zero the viscometer sensor before testing each cell
                print(f"Auto-zeroing viscometer for Cell {global_cell}...")
                web_interface.update_status(f"Auto-zeroing viscometer for Cell {global_cell}")
                zero_ok = client.safe_zero(reason=f"Cell {global_cell}", soft=True)
                if zero_ok is not None:
                    print("Viscometer auto-zero completed")
                else:
                    print(
                        f"Warning: Failed to auto-zero viscometer for Cell {global_cell} "
                        "(continuing after soft failure)"
                    )

                sleep_with_stop(5)
                # Stop viscometer once at safe position (never abort the run here).
                client.safe_stop(reason=f"Cell {global_cell} pre-measure", soft=True)

                try:
                    # Resolve per-cell RPMs before the cell test
                    cell_rpms = get_rpms_for_cell(global_cell)
                    discovery_handoff_z: Optional[float] = None
                    skip_initial_safe_move = False
                    discovery_rpm_for_landing: Optional[float] = None

                    if DISCOVERY_MODE_ENABLED and not is_calibration_like_run:
                        try:
                            from viscometry.discovery.runner import run_discovery_for_cell

                            eta_guess = DISCOVERY_ETA_GUESS_MAP.get(global_cell)
                            if eta_guess is not None and eta_guess <= 0:
                                eta_guess = None
                            web_interface.update_status(
                                f"Discovery: selecting RPM for Cell {global_cell}"
                            )
                            discovery_result, discovered_rpms = run_discovery_for_cell(
                                global_cell,
                                cnc,
                                client,
                                eta_guess=eta_guess,
                                material_label=CELL_CONTENT_MAP.get(global_cell),
                                move_fn=move_to_cell_position,
                                measure_fn=measure_torque_at_rpm,
                                row_resolver=global_cell_to_row_and_local,
                                measure_module=sys.modules[__name__],
                                probe_duration_s=DISCOVERY_PROBE_DURATION_S,
                                duck_torque_pct=DISCOVERY_DUCK_TORQUE_PCT,
                                web_emit=True,
                                max_screening_rpms=MAX_SCREENING_RPMS,
                            )
                            if not discovered_rpms:
                                status = discovery_result.get("status", "unknown")
                                reason = discovery_result.get("ladder_failure_reason") or status
                                print(
                                    f"  Discovery failed for Cell {global_cell}: {reason} "
                                    f"— skipping cell"
                                )
                                if status == "ladder_window_unreachable":
                                    failure_text = f"Cell {global_cell}: Torque Ladder Failure — {reason}"
                                else:
                                    failure_text = (
                                        f"Cell {global_cell}: discovery failed ({reason}) — skipped"
                                    )
                                web_interface.update_status(failure_text)
                                try:
                                    from viscometry.discovery.runner import discovery_result_to_web_payload

                                    web_interface.record_discovery_result(
                                        global_cell,
                                        discovery_result_to_web_payload(global_cell, discovery_result),
                                    )
                                except Exception:
                                    pass
                                termination_by_cell[global_cell] = f"discovery_{status}"
                                if status != "uncalibrated_cell":
                                    leave_reason = _retract_and_wash_after_in_sample_probe(
                                        cnc,
                                        client,
                                        pump,
                                        global_cell,
                                        f"discovery_{status}",
                                    )
                                    if leave_reason == "user_stop":
                                        run_ended_early = True
                                        break
                                continue
                            try:
                                from viscometry.discovery.runner import discovery_result_to_web_payload

                                discovery_result["screening_phase"] = "measuring"
                                web_interface.record_discovery_result(
                                    global_cell,
                                    discovery_result_to_web_payload(global_cell, discovery_result),
                                )
                            except Exception:
                                pass
                            cell_rpms = discovered_rpms
                            if discovery_result.get("discovery_route") == "thin_sample":
                                thin_floor = discovery_result.get("torque_floor_pct")
                                run_settings.set_cell_torque_floor_override(
                                    global_cell, thin_floor
                                )
                                print(
                                    f"  Thin-sample route: torque floor for Cell {global_cell} "
                                    f"lowered to {run_settings.effective_torque_floor(global_cell):.2f}%"
                                )
                            else:
                                run_settings.set_cell_torque_floor_override(global_cell, None)
                            print(
                                f"  Screening selected {len(cell_rpms)} speed(s) for Cell {global_cell}: "
                                f"{[format_rpm(r) for r in cell_rpms]} "
                                f"(status={discovery_result.get('status')})"
                            )
                            try:
                                web_interface.refresh_eta_after_discovery(
                                    discovered_rpms=list(cell_rpms),
                                    eta_estimate_cp=discovery_result.get("eta_estimate"),
                                )
                            except Exception as eta_exc:
                                print(f"  Warning: ETA refresh after discovery failed: {eta_exc}")
                            discovery_rpm_for_landing = float(cell_rpms[0])
                            discovery_handoff_z = discovery_result.get("target_z_mm")
                            skip_initial_safe_move = True
                            if discovery_handoff_z is not None:
                                print(
                                    f"  Discovery handoff: in-sample Z-scan from "
                                    f"Z={float(discovery_handoff_z):.3f}, "
                                    f"RPM={cell_rpms[0]:.2f}, no safe retract"
                                )
                            if DISCOVERY_HANDOFF_PAUSE_S > 0:
                                web_interface.update_status(
                                    f"Discovery complete — pausing {DISCOVERY_HANDOFF_PAUSE_S:.0f}s "
                                    f"before Z-scan for Cell {global_cell}"
                                )
                                sleep_with_stop(DISCOVERY_HANDOFF_PAUSE_S)
                        except Exception as discovery_exc:
                            print(
                                f"  Discovery error for Cell {global_cell}: {discovery_exc}"
                            )
                            traceback.print_exc()
                            web_interface.update_status(
                                f"Cell {global_cell}: discovery error — skipped"
                            )
                            termination_by_cell[global_cell] = "discovery_error"
                            try:
                                leave_reason = _retract_and_wash_after_in_sample_probe(
                                    cnc,
                                    client,
                                    pump,
                                    global_cell,
                                    "discovery_error",
                                )
                                if leave_reason == "user_stop":
                                    run_ended_early = True
                                    break
                            except Exception:
                                traceback.print_exc()
                            continue

                    print(f"  RPMs for Cell {global_cell}: {[format_rpm(r) for r in cell_rpms]}")
                    
                    # Determine status message and custom starting Z for recalibration / discovery handoff
                    custom_z = None
                    if RECALIBRATE_INDIVIDUAL_CELLS:
                        # Check if a custom starting Z is provided for this cell
                        custom_z = RECALIBRATION_CELLS.get(global_cell, None)
                        if custom_z is not None:
                            web_interface.update_status(f"Recalibrating cell {i+1}/{len(selected_cells)} (Cell {global_cell}, starting at Z={custom_z:.3f})")
                        else:
                            web_interface.update_status(f"Recalibrating cell {i+1}/{len(selected_cells)} (Cell {global_cell})")
                    elif skip_initial_safe_move and discovery_handoff_z is not None:
                        custom_z = float(discovery_handoff_z)
                    elif CALIBRATION_MODE:
                        web_interface.update_status(f"Calibrating cell {i+1}/{len(selected_cells)} (Cell {global_cell})")
                    else:
                        web_interface.update_status(
                            f"Testing Cell {global_cell} at RPMs {[format_rpm(r) for r in cell_rpms]}"
                        )

                    result = test_cell_dynamic_z_series(
                        cnc,
                        client,
                        global_cell,
                        row_config['safe_z'],        # Always pass the ROW default; calibration handled inside
                        row_config['max_z_travel'],
                        cell_rpms,
                        pump=None if is_calibration_like_run else pump,   # No pump in calibration/recalibration mode
                        custom_starting_z=custom_z,  # Pass custom starting Z if in recalibration or discovery handoff
                        skip_initial_safe_move=skip_initial_safe_move,
                    )
                    feedback_summary = {}
                    if isinstance(result, tuple):
                        if len(result) >= 3:
                            cell_data, _fill_thread, feedback_summary = result[0], result[1], result[2]
                        elif len(result) >= 2:
                            cell_data, _fill_thread = result[0], result[1]
                        else:
                            cell_data = result[0]
                            _fill_thread = None
                    else:
                        cell_data = result
                        _fill_thread = None
                    if _fill_thread is not None:
                        active_threads.append(_fill_thread)
                    all_data[global_cell] = cell_data
                    completed_cells.append(global_cell)
                    termination_by_cell[global_cell] = str(feedback_summary.get("exit_reason", "normal"))
                    print(f"Cell {global_cell} testing completed")

                    if (
                        DISCOVERY_MODE_ENABLED
                        and discovery_rpm_for_landing is not None
                        and not is_calibration_like_run
                    ):
                        _merge_discovery_landing_after_descent(
                            global_cell,
                            cell_data,
                            discovery_rpm_for_landing,
                            termination_by_cell[global_cell],
                        )

                    if is_calibration_like_run:
                        # Prefer classic 3-True pattern; fall back to runtime vote_hit /
                        # persistent hit_point_z so early-stop cells still open review.
                        rough_z = resolve_calibration_rough_z(
                            cell_data,
                            feedback_summary.get("hit_point_z"),
                        )
                        if rough_z is not None:
                            print(f"  Calibration: Cell {global_cell} rough hitpoint = {rough_z:.3f}")
                            calibration_cells[global_cell] = rough_z
                            snapshot = [
                                m for m in web_interface.measurement_data
                                if isinstance(m, dict) and int(m.get("cell_id", -1)) == int(global_cell)
                            ]
                            web_interface.add_calibration_review_cell(
                                global_cell,
                                rough_z,
                                snapshot,
                                calibration_offset=CALIBRATION_OFFSET,
                            )
                        else:
                            print(f"  Calibration: Cell {global_cell} — no reliable hitpoint found, skipping")
                        # Track calibration/recalibration progress for live cross-device UI sync.
                        web_interface.add_completed_cell(global_cell, termination_reason=termination_by_cell.get(global_cell, "normal"))
                        if CALIBRATION_MODE:
                            web_interface.update_status(f"Calibrated cell {i+1}/{len(selected_cells)} (Cell {global_cell})")
                        else:
                            web_interface.update_status(f"Recalibrated cell {i+1}/{len(selected_cells)} (Cell {global_cell})")
                        # NO washing in calibration/recalibration mode — move directly to next cell
                    else:
                        cell_term = termination_by_cell.get(global_cell, "normal")
                        snapshot = [
                            m for m in web_interface.measurement_data
                            if isinstance(m, dict) and int(m.get("cell_id", -1)) == int(global_cell)
                        ]
                        web_interface.add_experiment_review_cell(
                            global_cell,
                            snapshot,
                            termination_reason=cell_term,
                            is_partial=is_partial_termination(cell_term),
                            z_level_count=count_z_levels(all_data, global_cell),
                        )
                        web_interface.add_completed_cell(
                            global_cell,
                            termination_reason=cell_term,
                        )
                        if _characterization_is_enabled():
                            run_characterization_for_cell(
                                global_cell,
                                is_partial=is_partial_termination(cell_term),
                            )
                        elif normalize_viscosity_prediction_mode(VISCOSITY_PREDICTION_MODE) != "off":
                            run_predicted_viscosity_for_cell(
                                global_cell, cell_rpms, cell_data, feedback_summary
                            )
                        if cell_term == "user_stop":
                            run_ended_early = True
                            print(
                                f"Experiment stop requested during Cell {global_cell} — "
                                "ending run after saving cell data"
                            )
                            break
                        # Normal run: perform washing only after successful CNC retract
                        if pump and feedback_summary.get("cnc_retracted_ok"):
                            perform_washing_sequence(cnc, pump, global_cell, fill_thread=_fill_thread)
                        elif pump:
                            print(
                                f"Wash skipped for Cell {global_cell}: CNC safe retract failed "
                                f"(exit_reason={feedback_summary.get('exit_reason')})"
                            )
                            web_interface.update_status(
                                f"Cell {global_cell}: wash skipped — CNC retract failed"
                            )
                        else:
                            print(f"Warning: Pump not available, skipping washing for Cell {global_cell}")

                    print(f"Cell {global_cell} fully completed")

                except Exception as e:
                    print(f"Error during testing of Cell {global_cell}: {e}")
                    traceback.print_exc()
                    if CALIBRATION_MODE or RECALIBRATE_INDIVIDUAL_CELLS:
                        print("Saving partial results and terminating...")
                        if all_data:
                            save_partial_data(
                                all_data,
                                timestamp,
                                mode,
                                completed_cells,
                                run_experiment_name,
                                termination_by_cell=termination_by_cell,
                            )
                    raise  # Re-raise to trigger cleanup
        
            # All testing completed successfully
            print(f"\nAll dynamic analysis completed successfully!")
            print(f"Tested {len(completed_cells)} cells: {completed_cells}")
            print(f"Saving final results...")
            
            if CALIBRATION_MODE or RECALIBRATE_INDIVIDUAL_CELLS:
                web_interface.update_status("Saving final results...")
                csv_filename = save_dynamic_analysis_data(
                    all_data,
                    timestamp,
                    mode,
                    run_experiment_name,
                    termination_by_cell=termination_by_cell,
                )
                print(f"\nFINAL RESULTS SAVED TO: {csv_filename}")
                print(f"\nDynamic analysis experiment completed successfully at {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
                review_type = "recalibration" if RECALIBRATE_INDIVIDUAL_CELLS else "calibration"
                if web_interface.open_calibration_review_if_needed(
                    review_type, calibration_offset=CALIBRATION_OFFSET
                ):
                    web_interface.update_status(
                        "Run finished — review calibration data (Save or Discard each cell)"
                    )
                else:
                    web_interface.update_status("Experiment completed successfully")
            else:
                _finalize_regular_experiment_run(
                    all_data,
                    timestamp,
                    mode,
                    run_experiment_name,
                    termination_by_cell,
                    completed_cells,
                    selected_cells,
                    run_ended_early=run_ended_early,
                )
                print(f"\nDynamic analysis experiment completed successfully at {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
            
        except KeyboardInterrupt:
            print(f"\nExperiment interrupted by user")
            web_interface.update_status("Experiment interrupted by user")
            if CALIBRATION_MODE or RECALIBRATE_INDIVIDUAL_CELLS:
                if all_data:
                    print("Saving partial results...")
                    save_partial_data(
                        all_data,
                        timestamp,
                        mode,
                        completed_cells,
                        run_experiment_name,
                        termination_by_cell=termination_by_cell,
                    )
                review_type = "recalibration" if RECALIBRATE_INDIVIDUAL_CELLS else "calibration"
                web_interface.open_calibration_review_if_needed(
                    review_type, calibration_offset=CALIBRATION_OFFSET
                )
            else:
                _finalize_regular_experiment_run(
                    all_data,
                    timestamp,
                    mode,
                    run_experiment_name,
                    termination_by_cell,
                    completed_cells,
                    selected_cells,
                    run_ended_early=True,
                    default_termination="user_stop",
                )
        except Exception as e:
            print(f"Critical error during experiment: {e}")
            traceback.print_exc()
            web_interface.update_status(f"Error: {str(e)}")
            if CALIBRATION_MODE or RECALIBRATE_INDIVIDUAL_CELLS:
                if all_data:
                    print("Saving partial results...")
                    save_partial_data(
                        all_data,
                        timestamp,
                        mode,
                        completed_cells,
                        run_experiment_name,
                        termination_by_cell=termination_by_cell,
                    )
                review_type = "recalibration" if RECALIBRATE_INDIVIDUAL_CELLS else "calibration"
                web_interface.open_calibration_review_if_needed(
                    review_type, calibration_offset=CALIBRATION_OFFSET
                )
            else:
                _finalize_regular_experiment_run(
                    all_data,
                    timestamp,
                    mode,
                    run_experiment_name,
                    termination_by_cell,
                    completed_cells,
                    selected_cells,
                    run_ended_early=True,
                    default_termination="error",
                )
        finally:
            # Cleanup hardware
            print("Cleaning up hardware...")
            _reset_characterization_manager()
            web_interface.update_status("Cleaning up hardware...")
            web_interface.set_running_state(False)
            web_interface.set_instrument_status(cnc=False, viscometer=False, pump=False)
            try:
                if client:
                    client.safe_stop(reason="cleanup", soft=True)
                    client.close()
            except Exception:
                pass
            try:
                if pump:
                    # Emergency stop all pumps and motors
                    _safe_pump_send_tag(pump, b"0")
                    sleep_with_stop(1)
                    for _t in active_threads:
                        if _t and _t.is_alive():
                            print("Cleanup: waiting for fill/drain thread to finish...")
                            _t.join(timeout=10)
                    pump.close()
            except:
                pass
            try:
                if cnc:
                    stop_requested = web_interface.should_stop()
                    # #region agent log
                    _agent_debug_log(
                        hypothesis_id="H3",
                        location="run/controller.py:cleanup",
                        message="Cleanup CNC decision",
                        data={"stop_requested": stop_requested},
                    )
                    # #endregion agent log
                    if stop_requested:
                        web_interface.update_status("Stop requested — retracting to safe Z then homing")
                        web_interface.clear_stop_request()
                    web_interface.update_status("Cleanup: homing CNC")
                    try:
                        cnc.move_to_point_safe(0, 0, 0, speed=3000, allow_abort=False)
                        web_interface.update_position(0, 0, 0)
                        print("Cleanup: CNC move_to_point_safe(0,0,0) complete.")
                    except CNCMotionError as e:
                        print(f"Cleanup: safe move to origin failed ({e}), trying home()...")
                        try:
                            cnc.home(allow_abort=False)
                            web_interface.update_position(0, 0, 0)
                        except CNCMotionError as home_error:
                            print(f"Cleanup: CNC home fallback failed ({home_error})")
                    web_interface.update_status("Cleanup: CNC homed")
            except Exception as e:
                print(f"Cleanup: CNC shutdown error: {e}")
        print("Hardware cleanup completed")
        web_interface.update_status("Ready - Configure next run and press Start")
        # Continue the loop to wait for next start command

if __name__ == "__main__":
    main()
