"""
Web Interface for Automated Viscometry Platform
Provides real-time monitoring and control interface
"""

from flask import Flask, render_template, jsonify, request
from flask_socketio import SocketIO, emit
import copy
import threading
import time
import os
import math
import uuid
from typing import Dict, List, Tuple, Optional, Any
import json
from viscometry.calibration.store import (
    is_calibrated,
    get_calibration_summary,
    clear_calibration,
    save_calibration,
    update_calibration_for_cells,
)
from viscometry.lid.service import LidToolError, LidToolService
from viscometry.paths import EXPERIMENT_HISTORY_PATH, WEB_STATIC, WEB_TEMPLATES
from viscometry.wash_trial.service import WashTrialError, WashTrialService
from viscometry.timing.bootstrap import ensure_training_file
from viscometry.timing.features import rows_from_commit
from viscometry.timing.model import (
    estimate_discovery_probe_phase_s,
    load_posterior,
    predict_run_seconds,
    update_posterior_from_rows,
)
from viscometry.timing.training_store import append_rows

_ALL_DATA_Z_META_KEYS = frozenset({
    "_metrics",
    "_liquid_skipped_z",
    "_liquid_skip_torque_label",
    "_liquid_skip_probe_at_z",
})


def _coerce_all_data_keys(all_data: dict) -> dict:
    """Restore int/float dict keys after any JSON serialization round-trip."""
    if not isinstance(all_data, dict):
        return {}
    out: Dict = {}
    for cell_key, cell_data in all_data.items():
        if not isinstance(cell_data, dict):
            continue
        try:
            cell_id = int(cell_key)
        except (TypeError, ValueError):
            continue
        z_out: Dict = {}
        for z_key, z_data in cell_data.items():
            if not isinstance(z_data, dict):
                continue
            if isinstance(z_key, str) and z_key in _ALL_DATA_Z_META_KEYS:
                z_out[z_key] = z_data
                continue
            try:
                z_height = float(z_key)
            except (TypeError, ValueError):
                continue
            rpm_out: Dict = {}
            for rpm_key, measurements in z_data.items():
                if isinstance(rpm_key, str) and rpm_key in _ALL_DATA_Z_META_KEYS:
                    rpm_out[rpm_key] = measurements
                    continue
                try:
                    rpm = float(rpm_key)
                except (TypeError, ValueError):
                    rpm_out[rpm_key] = measurements
                    continue
                rpm_out[rpm] = measurements
            z_out[z_height] = rpm_out
        out[cell_id] = z_out
    return out


_RUN_START_TS_MATCH_EPS = 1e-3


def _csv_field(value) -> str:
    if value is None:
        return ""
    text = str(value)
    if any(ch in text for ch in ",\"\n\r"):
        return '"' + text.replace('"', '""') + '"'
    return text


def _characterization_csv_prefix(char_by_cell: dict, settings: dict) -> str:
    """One row per cell of n and K, written ahead of the measurement table."""
    if not isinstance(char_by_cell, dict) or not char_by_cell:
        return ""
    from viscometry.rheology.live_adapter import SUMMARY_KEY

    content = settings.get("cell_content_map") or {}
    if not isinstance(content, dict):
        content = {}
    rows = [
        "cell_id,cell_label,pathway,regime,n_stress,se_eff_n_stress,n_stress_ci_low,n_stress_ci_high,"
        "K_stress,se_log_K_stress,K_stress_ci_low,K_stress_ci_high,R2_stress,"
        "pathway_ambiguous,stress_fit_stage,n_idx,K_Pas_n,R2_amplitude"
    ]

    def _cell_sort_key(key):
        try:
            return (0, int(key))
        except (TypeError, ValueError):
            return (1, str(key))

    for key in sorted(char_by_cell.keys(), key=_cell_sort_key):
        cell_map = char_by_cell.get(key)
        if not isinstance(cell_map, dict):
            continue
        summary = cell_map.get(SUMMARY_KEY)
        if not isinstance(summary, dict):
            continue
        label = content.get(key)
        if label is None:
            try:
                label = content.get(int(key), "")
            except (TypeError, ValueError):
                label = ""
        n_idx = summary.get("n_idx")
        if n_idx is None:
            n_idx = summary.get("n")
        r2_amp = summary.get("R2_amplitude")
        if r2_amp is None:
            r2_amp = summary.get("R2_powerlaw")
        rows.append(",".join(_csv_field(value) for value in (
            key,
            label or "",
            summary.get("pathway"),
            summary.get("regime"),
            summary.get("n_stress"),
            summary.get("se_eff_n_stress"),
            summary.get("n_stress_ci_low"),
            summary.get("n_stress_ci_high"),
            summary.get("K_stress"),
            summary.get("se_log_K_stress"),
            summary.get("K_stress_ci_low"),
            summary.get("K_stress_ci_high"),
            summary.get("R2_stress"),
            summary.get("pathway_ambiguous"),
            summary.get("stress_fit_stage"),
            n_idx,
            summary.get("K_Pas_n"),
            r2_amp,
        )))
    if len(rows) == 1:
        return ""
    return "\n".join(rows) + "\n\n"


def _experiment_history_id_for_run(run_start_ts) -> str:
    try:
        ts = float(run_start_ts)
        if ts > 0:
            return f"exp-{int(ts * 1000)}"
    except (TypeError, ValueError):
        pass
    return f"exp-{int(time.time() * 1000)}"


def _finite_run_start_ts(entry: dict):
    if not isinstance(entry, dict):
        return None
    try:
        ts = float(entry.get("runStartTsSec"))
        if math.isfinite(ts) and ts > 0:
            return ts
    except (TypeError, ValueError):
        pass
    return None


def _run_start_ts_matches(a, b, eps: float = _RUN_START_TS_MATCH_EPS) -> bool:
    try:
        fa = float(a)
        fb = float(b)
    except (TypeError, ValueError):
        return False
    return math.isfinite(fa) and math.isfinite(fb) and fa > 0 and fb > 0 and abs(fa - fb) < eps


def _experiment_history_entry_rank(entry: dict) -> tuple:
    has_csv = 1 if entry.get("csv_filename") else 0
    try:
        count = int(entry.get("measurement_count") or 0)
    except (TypeError, ValueError):
        count = 0
    try:
        created = int(entry.get("created_at") or 0)
    except (TypeError, ValueError):
        created = 0
    return (has_csv, count, created)


def _string_key_cell_termination_reasons(reasons) -> Dict[str, str]:
    if not isinstance(reasons, dict):
        return {}
    out: Dict[str, str] = {}
    for key, value in reasons.items():
        try:
            out[str(int(key))] = str(value or "normal")
        except (TypeError, ValueError):
            out[str(key)] = str(value or "normal")
    return out


def _dedupe_experiment_history_list(entries: List[dict]) -> List[dict]:
    if not isinstance(entries, list):
        return []
    no_run_key: List[dict] = []
    by_run_start: Dict[float, dict] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        run_start = _finite_run_start_ts(entry)
        if run_start is None:
            no_run_key.append(entry)
            continue
        key = round(run_start, 3)
        existing = by_run_start.get(key)
        if existing is None or _experiment_history_entry_rank(entry) > _experiment_history_entry_rank(existing):
            by_run_start[key] = entry
    merged = list(by_run_start.values()) + no_run_key
    merged.sort(key=lambda e: int(e.get("created_at") or 0), reverse=True)
    return merged[:200]


class ViscometryWebInterface:
    def __init__(self, port=5002):
        self.project_root = str(WEB_TEMPLATES.parent)
        template_folder = str(WEB_TEMPLATES)
        static_folder = str(WEB_STATIC)
        
        self.app = Flask(__name__, template_folder=template_folder, static_folder=static_folder)
        self.app.config['SECRET_KEY'] = 'viscometry_secret_key'
        self.socketio = SocketIO(self.app, cors_allowed_origins="*")
        self.port = port
        
        # Current state
        self.current_position = {'x': 0, 'y': 0, 'z': 0}
        self.measurement_data = []
        self.current_cell = None
        self.current_rpm = 0
        self.current_torque_percent = 0.0
        self.current_z_measuring = None
        self.instrument_status = {'cnc': False, 'viscometer': False, 'pump': False}
        self.is_running = False
        self.experiment_start_ts: Optional[float] = None
        self.current_cell_start_ts: Optional[float] = None
        self.completed_cells: List[int] = []
        self.status_message = "Ready"
        self.control_lock = threading.Lock()
        self.start_requested_event = threading.Event()
        self.stop_requested_event = threading.Event()
        self.terminate_current_cell_requested_event = threading.Event()
        self.testing_control_lock = threading.Lock()
        self.testing_device_states = {
            'washing_rotor': 'idle',
            'drying_rotor': 'idle',
            'filling_pump': 'idle',
            'draining_pump': 'idle',
        }
        self.testing_request_in_progress = False
        self.testing_session_connected = False
        self.testing_session_last_error: Optional[str] = None
        self.pump_controller = None
        self.testing_pump_port = os.getenv('VISCOMETRY_PUMP_PORT', 'COM7')
        self.testing_pump_baud = int(os.getenv('VISCOMETRY_PUMP_BAUD', '115200'))
        self.testing_pump_virtual = os.getenv('VISCOMETRY_PUMP_VIRTUAL', '0') == '1'
        self.viscometer_health: Dict[str, Any] = {
            'state': 'idle',
            'ok': None,
            'message': 'Not checked yet',
            'error': None,
            'port': None,
            'baud': None,
            'checked_at': None,
        }
        self._viscometer_health_lock = threading.Lock()
        self.experiment_history_path = str(EXPERIMENT_HISTORY_PATH)
        self.experiment_history = []
        self.cell_termination_reasons: Dict[int, str] = {}
        self._load_experiment_history()
        self.timing_windows_by_cell: Dict[str, List[Dict[str, Any]]] = {}
        self.eta_predicted_total_s: Optional[float] = None
        self.eta_band_low_s: Optional[float] = None
        self.eta_band_high_s: Optional[float] = None
        self.eta_prediction_frozen: Optional[Dict[str, Any]] = None
        self.eta_phase: Optional[str] = None  # probing | measuring | None
        self._eta_n_rpms_override: Optional[int] = None
        self._eta_mu_cp_override: Optional[float] = None
        try:
            ensure_training_file()
        except Exception as exc:
            print(f"Warning: timing training bootstrap skipped ({exc})")
        self.runtime_settings = {
            'experiment_name': '',
            'testing_mode': 'custom',
            'selected_rows': [2],
            'selected_cells': [1],
            'lids_on_cells': [],
            'test_rpms': [0.8],
            'cell_rpm_map': {},
            'cell_content_map': {},
            'z_step_size': -0.02,
            'measurement_duration': 40.0,
            'sample_interval': 5.0,
            'dwell_seconds': 2.0,
            'inter_rpm_pause': 2.0,
            'feedback_control_enabled': True,
            'smart_early_exit_enabled': True,
            'fail_safe_enabled': True,
            'vote_hit_enabled': True,
            'smart_cv_threshold': 0.005,
            'smart_window_size': 3,
            'min_data_points_for_trend': 8,
            'r2_drag_min': 0.975,
            'r2_cv_min': 0.975,
            'r2_slope_min': 0.975,
            'hit_point_confidence_threshold': 0.8,
            'weight_2nd_deriv_drag': 0.2,
            'weight_2nd_deriv_cv': 0.2,
            'weight_2nd_deriv_slope': 0.2,
            'weight_r2_drag': 0.2,
            'weight_r2_cv': 0.2,
            'weight_r2_slope': 0.2,
            'baseline_n_calibration': 10,
            'baseline_z_threshold': 5.0,
            'torque_break_threshold': 100.0,
            'calibration_mode': False,
            'recalibrate_individual_cells': False,
            'recalibration_cells': {},
            'recalibration_ignore_max_z_travel': False,
            # Regular runs only: skip Z-levels when torque (first sample at elapsed >= SAMPLE_INTERVAL) is below threshold.
            'low_torque_liquid_contact_skip_enabled': True,
            'low_torque_liquid_contact_threshold_pct': 25.0,
            'viscosity_prediction_mode': 'off',
            'predicted_viscosity_enabled': False,
            'characterization_mode': 'off',
            'characterization_enabled': False,
            'save_all_sample_data': False,
            'z_start_offset_mm': 0.4,
            'discovery_mode_enabled': False,
            'discovery_eta_guess_map': {},
            'discovery_probe_duration_s': 60.0,
            'discovery_duck_torque_pct': 80.0,
            'discovery_duck_recovery_enabled': True,
            'discovery_duck_recovery_target_pct': 10.0,
            'discovery_duck_recovery_timeout_s': 90.0,
            'discovery_duck_recovery_plateau_rate': 0.1,
            'discovery_handoff_pause_s': 10.0,
            'discovery_proceed_with_run': True,
            'screening_enabled': False,
            'max_screening_rpms': 6,
        }
        self.predicted_viscosity_results: Dict = {}
        self.characterization_results: Dict = {}
        self.discovery_results_by_cell: Dict[str, dict] = {}
        self.rpm_torque_status_by_cell: Dict[int, Dict[str, str]] = {}
        # ========== Calibration state ==========
        self.calibration_mode = False         # True when a calibration run is active
        self._calibration_summary = {}        # Cached summary from last calibration check
        self._refresh_calibration_summary()   # Populate on startup
        self.calibration_review_session: Optional[dict] = None
        self._calibration_review_pending: Dict[str, Any] = {
            "completion_order": [],
            "cells": {},
        }
        self.experiment_review_session: Optional[dict] = None
        self._experiment_review_pending: Dict[str, Any] = {
            "completion_order": [],
            "cells": {},
        }
        self._experiment_review_run_context: Optional[Dict[str, Any]] = None

        # Platform configuration from your code
        self.X_LOW_BOUND = 0
        self.X_HIGH_BOUND = 600
        self.Y_LOW_BOUND = 0
        self.Y_HIGH_BOUND = 400
        
        # Cell configuration
        self.BASE_Y = 62
        self.Y_OFFSET = 67
        self.ROWS = [
            {'row_number': 1, 'base_x': 10, 'safe_z': -65.5, 'max_z_travel': -66.500},
            {'row_number': 2, 'base_x': 85, 'safe_z': -65.5, 'max_z_travel': -66.500},
            {'row_number': 3, 'base_x': 309, 'safe_z': -64.5, 'max_z_travel': -66.500}
        ]
        
        # Wash stations
        self.WASH_STATION1_X = 383
        self.WASH_STATION1_Y = 68
        self.WASH_STATION2_X = 383
        self.WASH_STATION2_Y = 147
        self.lid_tool = LidToolService(self)
        self.wash_trial = WashTrialService(self)
        # Session lid markers for the next/current experiment run.
        self.lid_phase: Optional[str] = None  # None | "picking_up"
        self.lid_phase_cell: Optional[int] = None

        self.setup_routes()
        
        # Create templates and static directories
        self.create_directories()
        
    def create_directories(self):
        """Create necessary directories for web interface"""
        os.makedirs(WEB_TEMPLATES, exist_ok=True)
        os.makedirs(WEB_STATIC / "css", exist_ok=True)
        os.makedirs(WEB_STATIC / "js", exist_ok=True)
        os.makedirs(WEB_STATIC / "images", exist_ok=True)
        
    def setup_routes(self):
        """Setup Flask routes"""
        
        @self.app.route('/')
        def index():
            return render_template('index.html')
            
        @self.app.route('/api/status')
        def get_status():
            return jsonify({
                'position': self.current_position,
                'current_cell': self.current_cell,
                'current_rpm': self.current_rpm,
                'current_torque_percent': self.current_torque_percent,
                'current_z_measuring': self.current_z_measuring,
                'instrument_status': self.instrument_status,
                'is_running': self.is_running,
                'experiment_start_ts': self.experiment_start_ts,
                'current_cell_start_ts': self.current_cell_start_ts,
                'completed_cells': self.completed_cells,
                'cell_termination_reasons': self.cell_termination_reasons,
                'status_message': self.status_message,
                'manual_terminate_current_cell_requested': self.should_terminate_current_cell(),
                'testing_status': self.get_testing_status(),
                'cell_positions': self.get_cell_positions(),
                'eta_predicted_total_s': self.eta_predicted_total_s,
                'eta_band_low_s': self.eta_band_low_s,
                'eta_band_high_s': self.eta_band_high_s,
                'wash_stations': [
                    {'id': 1, 'x': self.WASH_STATION1_X, 'y': self.WASH_STATION1_Y},
                    {'id': 2, 'x': self.WASH_STATION2_X, 'y': self.WASH_STATION2_Y}
                ],
                'bounds': {
                    'x_min': self.X_LOW_BOUND, 'x_max': self.X_HIGH_BOUND,
                    'y_min': self.Y_LOW_BOUND, 'y_max': self.Y_HIGH_BOUND
                }
            })
            
        @self.app.route('/api/measurement_data')
        def get_measurement_data():
            try:
                return jsonify(self.measurement_data)
            except Exception as e:
                print(f"Error in get_measurement_data: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/predicted_viscosity')
        def get_predicted_viscosity():
            try:
                with self.control_lock:
                    return jsonify(self.predicted_viscosity_results)
            except Exception as e:
                print(f"Error in get_predicted_viscosity: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/characterization')
        def get_characterization():
            try:
                with self.control_lock:
                    return jsonify(self.characterization_results)
            except Exception as e:
                print(f"Error in get_characterization: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/control_settings', methods=['GET', 'POST'])
        def control_settings():
            try:
                if request.method == 'GET':
                    return jsonify(self.get_runtime_settings())

                payload = request.get_json(silent=True) or {}
                settings = self.update_runtime_settings(payload)
                return jsonify(settings)
            except Exception as e:
                print(f"Error in control_settings: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/lid/readiness', methods=['GET', 'POST'])
        def api_lid_readiness():
            try:
                from viscometry.lid.run_ops import readiness_for_cells

                payload = request.get_json(silent=True) or {}
                raw = payload.get('cells', payload.get('selected_cells', payload.get('lids_on_cells')))
                if raw is None and request.method == 'GET':
                    raw = request.args.get('cells', '')
                if raw is None:
                    raw = self.runtime_settings.get('lids_on_cells') or []
                cells = self._parse_selected_cells_from_payload({'selected_cells': raw})
                report = readiness_for_cells(cells)
                report['lids_on_cells'] = list(self.runtime_settings.get('lids_on_cells') or [])
                return jsonify(report)
            except Exception as e:
                print(f"Error in api_lid_readiness: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/run/start', methods=['POST'])
        def api_run_start():
            try:
                payload = request.get_json(silent=True) or {}
                self._start_regular_run(payload)
                self.update_status('Start command received from web interface')
                return jsonify({'ok': True, 'status_message': self.status_message})
            except ValueError as e:
                return jsonify({'error': str(e)}), 400
            except Exception as e:
                print(f"Error in api_run_start: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/run/start_discovery', methods=['POST'])
        def api_run_start_discovery():
            try:
                payload = request.get_json(silent=True) or {}
                self._start_discovery_run(payload)
                self.update_status('Discovery run start command received')
                return jsonify({'ok': True, 'status_message': self.status_message})
            except ValueError as e:
                return jsonify({'error': str(e)}), 400
            except Exception as e:
                print(f"Error in api_run_start_discovery: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/discovery/config', methods=['GET'])
        def api_discovery_config():
            try:
                from viscometry.discovery.mode import load_discovery_config

                cfg = load_discovery_config()
                return jsonify({
                    'k_bulk': cfg.k_bulk,
                    'target_torque_bulk': cfg.target_torque,
                    'torque_window_bulk': list(cfg.torque_window),
                    'hit_point_offset_mm': cfg.hit_point_offset_mm,
                    'valid_rpms': list(cfg.valid_rpms),
                    'cold_start_rpm': cfg.cold_start_rpm,
                    'a_cal': cfg.a_cal,
                    'b_cal': cfg.b_cal,
                    'rpm_min': cfg.rpm_min,
                    'rpm_max': cfg.rpm_max,
                    'rpm_selection_mode': cfg.rpm_selection_mode,
                    'surface_torque_ref': cfg.surface_torque_ref,
                    'a_cal_r_squared': cfg.a_cal_r_squared,
                    'discovery_stage2_enabled': cfg.discovery_stage2_enabled,
                    'ladder_targets': list(cfg.ladder_targets),
                    'ladder_tolerance_pct': cfg.ladder_tolerance_pct,
                    'newtonian_n_threshold': cfg.newtonian_n_threshold,
                    'squeeze_boundary_base': cfg.squeeze_boundary_base,
                    'hello_probe_rpm': cfg.hello_probe_rpm,
                    'ladder_max_iterations_per_target': cfg.ladder_max_iterations_per_target,
                    'landing_torque_window': list(cfg.landing_torque_window),
                    'min_ladder_points_for_fit': cfg.min_ladder_points_for_fit,
                    'min_power_law_r_squared': cfg.min_power_law_r_squared,
                })
            except Exception as e:
                print(f"Error in api_discovery_config: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/run/stop', methods=['POST'])
        def api_run_stop():
            try:
                self.request_stop()
                self.update_status('Stop command received from web interface')
                return jsonify({'ok': True, 'status_message': self.status_message})
            except Exception as e:
                print(f"Error in api_run_stop: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/run/terminate_current_cell', methods=['POST'])
        def api_run_terminate_current_cell():
            try:
                self.request_terminate_current_cell()
                self.update_status(
                    'Manual termination queued — will end after the current RPM at this Z finishes'
                )
                return jsonify({'ok': True, 'status_message': self.status_message})
            except Exception as e:
                print(f"Error in api_run_terminate_current_cell: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/testing/status', methods=['GET'])
        def api_testing_status():
            try:
                return jsonify(self.get_testing_status())
            except Exception as e:
                print(f"Error in api_testing_status: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/testing/start', methods=['POST'])
        def api_testing_start():
            try:
                payload = request.get_json(silent=True) or {}
                device = str(payload.get('device') or '').strip()
                return self._handle_testing_action(device=device, action='start')
            except Exception as e:
                print(f"Error in api_testing_start: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/testing/stop', methods=['POST'])
        def api_testing_stop():
            try:
                payload = request.get_json(silent=True) or {}
                device = str(payload.get('device') or '').strip()
                return self._handle_testing_action(device=device, action='stop')
            except Exception as e:
                print(f"Error in api_testing_stop: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/testing/stop_all', methods=['POST'])
        def api_testing_stop_all():
            try:
                result = self.stop_all_testing_devices()
                return jsonify(result), (200 if result.get('ok') else 400)
            except Exception as e:
                print(f"Error in api_testing_stop_all: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/testing/lid', methods=['GET'])
        def api_testing_lid_status():
            try:
                return jsonify(self.lid_tool.status())
            except Exception as e:
                print(f"Error in api_testing_lid_status: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/testing/lid/read', methods=['POST'])
        def api_testing_lid_read():
            return self._lid_response(self.lid_tool.read_position)

        @self.app.route('/api/testing/lid/jog', methods=['POST'])
        def api_testing_lid_jog():
            payload = request.get_json(silent=True) or {}
            axis = str(payload.get('axis') or '').strip().lower()
            try:
                delta = float(payload.get('delta'))
            except (TypeError, ValueError):
                return jsonify({'ok': False, 'error': 'Jog step must be a number.', 'lid': self.lid_tool.status()}), 400
            return self._lid_response(lambda: self.lid_tool.jog(axis, delta))

        @self.app.route('/api/testing/lid/save', methods=['POST'])
        def api_testing_lid_save():
            payload = request.get_json(silent=True) or {}
            pose = str(payload.get('pose') or '').strip()
            return self._lid_response(lambda: self.lid_tool.save_pose(pose))

        @self.app.route('/api/testing/lid/pickup', methods=['POST'])
        def api_testing_lid_pickup():
            payload = request.get_json(silent=True) or {}
            try:
                cell = int(payload.get('cell'))
            except (TypeError, ValueError):
                return jsonify({'ok': False, 'error': 'Cell must be between 1 and 18.', 'lid': self.lid_tool.status()}), 400
            return self._lid_response(lambda: self.lid_tool.pickup(cell))

        @self.app.route('/api/testing/lid/return', methods=['POST'])
        def api_testing_lid_return():
            return self._lid_response(self.lid_tool.return_lid)

        @self.app.route('/api/testing/lid/parking', methods=['POST'])
        def api_testing_lid_parking():
            payload = request.get_json(silent=True) or {}
            try:
                row = int(payload.get('row'))
            except (TypeError, ValueError):
                return jsonify({'ok': False, 'error': 'Highway must be 1, 4, or 8.', 'lid': self.lid_tool.status()}), 400
            return self._lid_response(lambda: self.lid_tool.move_to_parking(row))

        @self.app.route('/api/testing/lid/park', methods=['POST'])
        def api_testing_lid_park():
            return self._lid_response(self.lid_tool.park_lid)

        @self.app.route('/api/testing/lid/dock', methods=['POST'])
        def api_testing_lid_dock():
            payload = request.get_json(silent=True) or {}
            try:
                dock = int(payload.get('dock'))
            except (TypeError, ValueError):
                return jsonify({'ok': False, 'error': 'Dock must be 1, 2, or 3.', 'lid': self.lid_tool.status()}), 400
            return self._lid_response(lambda: self.lid_tool.move_to_dock(dock))

        @self.app.route('/api/testing/lid/home', methods=['POST'])
        def api_testing_lid_home():
            return self._lid_response(self.lid_tool.home)

        @self.app.route('/api/testing/lid/stop', methods=['POST'])
        def api_testing_lid_stop():
            try:
                self.lid_tool.request_stop()
                self.update_status('Testing: lid motion stop requested')
                return jsonify({'ok': True, 'message': 'Stop requested', 'lid': self.lid_tool.status()})
            except Exception as e:
                print(f"Error in api_testing_lid_stop: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/testing/wash_trial', methods=['GET'])
        def api_testing_wash_trial_status():
            try:
                return jsonify(self.wash_trial.status())
            except Exception as e:
                print(f"Error in api_testing_wash_trial_status: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/testing/wash_trial/run', methods=['POST'])
        def api_testing_wash_trial_run():
            payload = request.get_json(silent=True) or {}
            try:
                cell = int(payload.get('cell'))
            except (TypeError, ValueError):
                return jsonify({
                    'ok': False,
                    'error': 'Cell must be between 1 and 18.',
                    'wash_trial': self.wash_trial.status(),
                }), 400
            fast_scrub = bool(payload.get('fast_scrub', False))
            return self._wash_trial_response(
                lambda: self.wash_trial.run(cell, fast_scrub=fast_scrub)
            )

        @self.app.route('/api/testing/wash_trial/stop', methods=['POST'])
        def api_testing_wash_trial_stop():
            try:
                self.wash_trial.request_stop()
                self.update_status('Testing: wash trial stop requested')
                return jsonify({
                    'ok': True,
                    'message': 'Stop requested',
                    'wash_trial': self.wash_trial.status(),
                })
            except Exception as e:
                print(f"Error in api_testing_wash_trial_stop: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/testing/viscometer', methods=['GET'])
        def api_testing_viscometer_status():
            try:
                return jsonify(self.get_viscometer_health())
            except Exception as e:
                print(f"Error in api_testing_viscometer_status: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/testing/viscometer/check', methods=['POST'])
        def api_testing_viscometer_check():
            try:
                result = self.check_viscometer_health()
                status_code = 200 if result.get('ok') else 502
                if result.get('state') == 'busy':
                    status_code = 409
                return jsonify(result), status_code
            except Exception as e:
                print(f"Error in api_testing_viscometer_check: {e}")
                return jsonify({'ok': False, 'state': 'error', 'error': str(e)}), 500

        @self.app.route('/api/experiment_history', methods=['GET', 'POST'])
        def experiment_history():
            try:
                if request.method == 'GET':
                    return jsonify(self.get_experiment_history())

                payload = request.get_json(silent=True) or {}
                self.add_experiment_history_entry(payload)
                return jsonify({'ok': True})
            except Exception as e:
                print(f"Error in experiment_history: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/experiment_history/<experiment_id>', methods=['DELETE'])
        def experiment_history_delete(experiment_id):
            try:
                removed = self.delete_experiment_history_entry(experiment_id)
                return jsonify({'ok': removed})
            except Exception as e:
                print(f"Error in experiment_history_delete: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/recompute_characterization', methods=['POST'])
        def recompute_characterization():
            try:
                from viscometry.rheology.live_adapter import recompute_characterization_from_measurements

                payload = request.get_json(silent=True) or {}
                cells = payload.get("cells") or []
                measurements = payload.get("measurements") or []
                settings = payload.get("settings") or {}
                torque_floor = 0.0
                for floor_key in (
                    "low_torque_liquid_contact_threshold_pct",
                    "first_sample_torque_floor_pct",
                    "torque_floor_pct",
                ):
                    raw_floor = settings.get(floor_key)
                    if raw_floor is None or raw_floor == "":
                        continue
                    try:
                        torque_floor = float(raw_floor)
                    except (TypeError, ValueError):
                        continue
                    break
                hit_raw = payload.get("hit_point_z_by_cell") or {}
                hit_map = {
                    int(k): float(v)
                    for k, v in hit_raw.items()
                    if v is not None
                }
                result = recompute_characterization_from_measurements(
                    cells,
                    measurements,
                    torque_floor_pct=torque_floor,
                    hit_point_z_by_cell=hit_map or None,
                    excluded_rpms_by_cell=payload.get("excluded_rpms_by_cell") or None,
                    excluded_heights_by_cell=payload.get("excluded_heights_by_cell") or None,
                    torque_floor_pct_by_cell=payload.get("torque_floor_pct_by_cell") or None,
                    newtonian_auto_trim_by_cell=payload.get("newtonian_auto_trim_by_cell") or None,
                )
                return jsonify(result)
            except Exception as e:
                print(f"Error in recompute_characterization: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/calibration/status', methods=['GET'])
        def calibration_status():
            try:
                self._refresh_calibration_summary()
                return jsonify(self._calibration_summary)
            except Exception as e:
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/calibration/clear', methods=['POST'])
        def calibration_clear():
            try:
                clear_calibration()
                self._refresh_calibration_summary()
                self.socketio.emit('calibration_status_update', self._calibration_summary)
                return jsonify({'ok': True})
            except Exception as e:
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/calibration/review', methods=['GET'])
        def api_calibration_review_get():
            try:
                return jsonify(self.get_calibration_review_session())
            except Exception as e:
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/calibration/review/decision', methods=['POST'])
        def api_calibration_review_decision():
            try:
                payload = request.get_json(silent=True) or {}
                session_id = payload.get('session_id')
                cell_id = payload.get('cell_id')
                action = payload.get('action')
                session = self.apply_calibration_review_decision(session_id, cell_id, action)
                return jsonify({'ok': True, 'session': session})
            except ValueError as e:
                return jsonify({'error': str(e)}), 400
            except Exception as e:
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/calibration/review/commit', methods=['POST'])
        def api_calibration_review_commit():
            try:
                payload = request.get_json(silent=True) or {}
                session_id = payload.get('session_id')
                result = self.commit_calibration_review(session_id)
                return jsonify({'ok': True, **result})
            except ValueError as e:
                return jsonify({'error': str(e)}), 400
            except Exception as e:
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/experiment/review', methods=['GET'])
        def api_experiment_review_get():
            try:
                return jsonify(self.get_experiment_review_session())
            except Exception as e:
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/experiment/review/decision', methods=['POST'])
        def api_experiment_review_decision():
            try:
                payload = request.get_json(silent=True) or {}
                session_id = payload.get('session_id')
                cell_id = payload.get('cell_id')
                action = payload.get('action')
                session = self.apply_experiment_review_decision(session_id, cell_id, action)
                return jsonify({'ok': True, 'session': session})
            except ValueError as e:
                return jsonify({'error': str(e)}), 400
            except Exception as e:
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/experiment/review/commit', methods=['POST'])
        def api_experiment_review_commit():
            try:
                payload = request.get_json(silent=True) or {}
                session_id = payload.get('session_id')
                result = self.commit_experiment_review(session_id)
                return jsonify({'ok': True, **result})
            except ValueError as e:
                return jsonify({'error': str(e)}), 400
            except Exception as e:
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/run/start_calibration', methods=['POST'])
        def api_run_start_calibration():
            try:
                self._reject_start_if_review_pending()
                payload = request.get_json(silent=True) or {}
                # Force calibration_mode flag into settings before starting
                payload['calibration_mode'] = True
                payload.update(self._calibration_safe_runtime_overrides())
                self.update_runtime_settings(payload)
                self.calibration_mode = True
                self.request_start()
                self.update_status('Calibration run started')
                return jsonify({'ok': True, 'status_message': self.status_message})
            except ValueError as e:
                return jsonify({'error': str(e)}), 400
            except Exception as e:
                return jsonify({'error': str(e)}), 500
        
        @self.app.route('/api/run/start_recalibration', methods=['POST'])
        def api_run_start_recalibration():
            try:
                self._reject_start_if_review_pending()
                payload = request.get_json(silent=True) or {}
                # Force individual cell recalibration flags
                payload['recalibrate_individual_cells'] = True
                payload['calibration_mode'] = False  # Not full calibration, individual only
                payload.update(self._calibration_safe_runtime_overrides())
                self.update_runtime_settings(payload)
                self.calibration_mode = True  # Mark as in calibration-like mode for UI purposes
                self.request_start()
                self.broadcast_calibration_mode()
                self.update_status('Individual cell recalibration run started')
                return jsonify({'ok': True, 'status_message': self.status_message})
            except ValueError as e:
                return jsonify({'error': str(e)}), 400
            except Exception as e:
                return jsonify({'error': str(e)}), 500
            
        @self.socketio.on('connect')
        def handle_connect():
            try:
                emit('status_update', self.get_status_dict())
                emit('control_settings_update', self.get_runtime_settings())
                review_session = self.get_calibration_review_session()
                if review_session:
                    emit('calibration_review_open', review_session)
                exp_review = self.get_experiment_review_session()
                if exp_review:
                    emit('experiment_review_open', exp_review)
                # Send current calibration status
                try:
                    self._refresh_calibration_summary()
                    emit('calibration_status_update', self._calibration_summary)
                except Exception:
                    pass
            except Exception as e:
                print(f"Error in handle_connect: {e}")
                try:
                    emit('error', {'message': str(e)})
                except:
                    pass

        @self.socketio.on('update_control_settings')
        def handle_update_control_settings(payload):
            try:
                settings = self.update_runtime_settings(payload or {})
                emit('control_settings_update', settings, broadcast=True)
            except Exception as e:
                print(f"Error in handle_update_control_settings: {e}")
                try:
                    emit('error', {'message': str(e)})
                except:
                    pass

        @self.socketio.on('start_run')
        def handle_start_run(payload=None):
            try:
                run_payload = payload if isinstance(payload, dict) else {}
                self._start_regular_run(run_payload)
                emit('status_update', {'status_message': 'Start command received from web interface'}, broadcast=True)
            except Exception as e:
                print(f"Error in handle_start_run: {e}")
                try:
                    emit('error', {'message': str(e)})
                except:
                    pass

        @self.socketio.on('stop_run')
        def handle_stop_run():
            try:
                self.request_stop()
                emit('status_update', {'status_message': 'Stop command received from web interface'}, broadcast=True)
            except Exception as e:
                print(f"Error in handle_stop_run: {e}")
                try:
                    emit('error', {'message': str(e)})
                except:
                    pass

        @self.socketio.on('terminate_current_cell')
        def handle_terminate_current_cell():
            try:
                self.request_terminate_current_cell()
                emit(
                    'status_update',
                    {
                        'status_message': (
                            'Manual termination queued — will end after the current RPM at this Z finishes'
                        )
                    },
                    broadcast=True,
                )
            except Exception as e:
                print(f"Error in handle_terminate_current_cell: {e}")
                try:
                    emit('error', {'message': str(e)})
                except:
                    pass
            
    def get_cell_positions(self) -> List[Dict]:
        """Calculate positions for all 18 cells"""
        cells = []
        for row_idx, row in enumerate(self.ROWS):
            for cell_idx in range(6):  # 6 cells per row
                global_cell_num = row_idx * 6 + cell_idx + 1
                x = row['base_x']
                y = self.BASE_Y + cell_idx * self.Y_OFFSET
                cells.append({
                    'id': global_cell_num,
                    'x': x,
                    'y': y,
                    'row': row_idx + 1,
                    'local_cell': cell_idx + 1
                })
        return cells
        
    def get_status_dict(self) -> Dict:
        """Get current status as dictionary"""
        try:
            runtime = self.get_runtime_settings()
            recalibration_cells = runtime.get('recalibration_cells') if isinstance(runtime, dict) else {}
            recalibration_target_count = len(recalibration_cells) if isinstance(recalibration_cells, dict) else 0
            recalibration_mode_active = bool(self.calibration_mode and runtime.get('recalibrate_individual_cells', False))
            discovery_enabled = bool((runtime or {}).get('discovery_mode_enabled', False)) if isinstance(runtime, dict) else False
            return {
                'position': self.current_position,
                'current_cell': self.current_cell,
                'current_rpm': self.current_rpm,
                'current_torque_percent': self.current_torque_percent,
                'current_z_measuring': self.current_z_measuring,
                'instrument_status': self.instrument_status,
                'is_running': self.is_running,
                'experiment_start_ts': self.experiment_start_ts,
                'current_cell_start_ts': self.current_cell_start_ts,
                'completed_cells': self.completed_cells,
                'cell_termination_reasons': self.cell_termination_reasons,
                'status_message': self.status_message,
                'manual_terminate_current_cell_requested': self.should_terminate_current_cell(),
                'measurement_data': self.measurement_data,
                'eta_predicted_total_s': self.eta_predicted_total_s,
                'eta_band_low_s': self.eta_band_low_s,
                'eta_band_high_s': self.eta_band_high_s,
                'control_settings': runtime
                ,
                'calibration_summary': self._calibration_summary,
                'calibration_mode': self.calibration_mode,
                'recalibration_mode_active': recalibration_mode_active,
                'recalibration_target_count': recalibration_target_count,
                'predicted_viscosity_results': self._copy_predicted_viscosity_results(),
                'characterization_results': self._copy_characterization_results(),
                'discovery_results_by_cell': self._copy_discovery_results_by_cell(),
                'discovery_mode_active': bool(self.is_running and discovery_enabled),
                'calibration_review': self.get_calibration_review_session(),
                'calibration_review_pending': self.has_pending_calibration_review(),
                'experiment_review': self.get_experiment_review_session(),
                'experiment_review_pending': self.has_pending_experiment_review(),
                'lids_on_cells': list((runtime or {}).get('lids_on_cells') or []),
                'lid_phase': self.lid_phase,
                'lid_phase_cell': self.lid_phase_cell,
            }
        except Exception as e:
            print(f"Error in get_status_dict: {e}")
            # Return minimal safe status on error
            return {
                'position': self.current_position,
                'current_cell': self.current_cell,
                'current_rpm': self.current_rpm,
                'current_torque_percent': self.current_torque_percent,
                'current_z_measuring': self.current_z_measuring,
                'instrument_status': self.instrument_status,
                'is_running': self.is_running,
                'experiment_start_ts': self.experiment_start_ts,
                'current_cell_start_ts': self.current_cell_start_ts,
                'completed_cells': self.completed_cells,
                'cell_termination_reasons': self.cell_termination_reasons,
                'status_message': f"Error building status: {str(e)[:100]}",
                'manual_terminate_current_cell_requested': self.should_terminate_current_cell(),
                'measurement_data': [],
                'control_settings': {}
                ,
                'lids_on_cells': [],
                'lid_phase': None,
                'lid_phase_cell': None,
                'calibration_summary': {'is_calibrated': False, 'calibrated_at': None, 'cell_count': 0, 'cell_calibrated_at': {}, 'cells': {}},
                'calibration_mode': False,
                'recalibration_mode_active': False,
                'recalibration_target_count': 0,
                'predicted_viscosity_results': {},
                'discovery_results_by_cell': {},
                'discovery_mode_active': False,
                'calibration_review': None,
                'calibration_review_pending': False,
                'experiment_review': None,
                'experiment_review_pending': False,
            }

    def has_pending_calibration_review(self) -> bool:
        with self.control_lock:
            return self.calibration_review_session is not None

    def has_pending_experiment_review(self) -> bool:
        with self.control_lock:
            return self.experiment_review_session is not None

    def _reject_start_if_calibration_review_pending(self) -> None:
        if self.has_pending_calibration_review():
            raise ValueError(
                "Finish the calibration save review (Save or Discard each cell) before starting a new run."
            )

    def _reject_start_if_experiment_review_pending(self) -> None:
        if self.has_pending_experiment_review():
            raise ValueError(
                "Finish the experiment data review (Save or Discard each cell) before starting a new run."
            )

    def _reject_start_if_review_pending(self) -> None:
        self._reject_start_if_calibration_review_pending()
        self._reject_start_if_experiment_review_pending()

    def reset_calibration_review_pending(self) -> None:
        with self.control_lock:
            self._calibration_review_pending = {"completion_order": [], "cells": {}}

    def add_calibration_review_cell(
        self,
        cell_id: int,
        rough_z: float,
        measurements: Optional[List[dict]] = None,
        calibration_offset: float = 0.4,
    ) -> None:
        """Queue a completed cell with a rough hitpoint for post-run review."""
        key = str(int(cell_id))
        rough = float(rough_z)
        safe_z = rough + float(calibration_offset)
        snapshot = []
        if measurements:
            for row in measurements:
                if not isinstance(row, dict):
                    continue
                snapshot.append({
                    "height": row.get("height"),
                    "rotational_drag": row.get("rotational_drag"),
                    "torque_percent": row.get("torque_percent"),
                    "rpm": row.get("rpm"),
                    "timestamp": row.get("timestamp"),
                })
        with self.control_lock:
            pending = self._calibration_review_pending
            if key not in pending["cells"]:
                pending["completion_order"].append(int(cell_id))
            pending["cells"][key] = {
                "cell_id": int(cell_id),
                "rough_z": rough,
                "safe_z": safe_z,
                "measurements": snapshot,
            }

    def _build_review_session_from_pending(
        self,
        run_type: str,
        calibration_offset: float = 0.4,
    ) -> Optional[dict]:
        with self.control_lock:
            pending = self._calibration_review_pending
            order = list(pending.get("completion_order") or [])
            raw_cells = pending.get("cells") or {}
            if not order or not raw_cells:
                return None
            cells_out = {}
            for cid in order:
                key = str(int(cid))
                entry = raw_cells.get(key)
                if not entry:
                    continue
                cells_out[key] = {
                    "cell_id": int(entry["cell_id"]),
                    "rough_z": float(entry["rough_z"]),
                    "safe_z": float(entry["safe_z"]),
                    "measurements": list(entry.get("measurements") or []),
                    "decision": "pending",
                }
            if not cells_out:
                return None
            session = {
                "session_id": str(uuid.uuid4()),
                "run_type": run_type if run_type in ("calibration", "recalibration") else "recalibration",
                "calibration_offset": float(calibration_offset),
                "completion_order": [int(c) for c in order if str(c) in cells_out],
                "cells": cells_out,
                "queued_saves": {},
            }
            self.calibration_review_session = session
            self._calibration_review_pending = {"completion_order": [], "cells": {}}
            return self._public_review_session_locked()

    def _public_review_session_locked(self) -> Optional[dict]:
        session = self.calibration_review_session
        if not session:
            return None
        cells = {}
        for key, cell in (session.get("cells") or {}).items():
            cells[key] = dict(cell)
        return {
            "session_id": session.get("session_id"),
            "run_type": session.get("run_type"),
            "calibration_offset": session.get("calibration_offset"),
            "completion_order": list(session.get("completion_order") or []),
            "cells": cells,
            "queued_saves": dict(session.get("queued_saves") or {}),
        }

    def get_calibration_review_session(self) -> Optional[dict]:
        with self.control_lock:
            return self._public_review_session_locked()

    def open_calibration_review_if_needed(
        self,
        run_type: str,
        calibration_offset: float = 0.4,
    ) -> bool:
        """Open review modal when at least one cell with a rough hitpoint was queued."""
        if self.has_pending_calibration_review():
            return True
        session = self._build_review_session_from_pending(run_type, calibration_offset)
        if not session:
            return False
        try:
            self.socketio.emit("calibration_review_open", session)
            self.update_status("Review calibration data — Save or Discard each cell")
        except Exception as e:
            print(f"Warning: failed to emit calibration_review_open: {e}")
        return True

    def apply_calibration_review_decision(
        self,
        session_id: str,
        cell_id: int,
        action: str,
    ) -> dict:
        action_norm = str(action or "").strip().lower()
        if action_norm not in ("save", "discard"):
            raise ValueError("action must be 'save' or 'discard'")
        key = str(int(cell_id))
        with self.control_lock:
            session = self.calibration_review_session
            if not session or session.get("session_id") != session_id:
                raise ValueError("No active calibration review session")
            cells = session.get("cells") or {}
            if key not in cells:
                raise ValueError(f"Cell {cell_id} is not in the review session")
            cell = cells[key]
            if cell.get("decision") != "pending":
                raise ValueError(f"Cell {cell_id} was already resolved")
            rough_z = float(cell["rough_z"])
            if action_norm == "save":
                cell["decision"] = "saved"
                session.setdefault("queued_saves", {})[key] = rough_z
            else:
                cell["decision"] = "discarded"
            public = self._public_review_session_locked()
        try:
            self.socketio.emit("calibration_review_update", public)
        except Exception as e:
            print(f"Warning: failed to emit calibration_review_update: {e}")
        return public

    def commit_calibration_review(self, session_id: str) -> dict:
        with self.control_lock:
            session = self.calibration_review_session
            if not session or session.get("session_id") != session_id:
                raise ValueError("No active calibration review session")
            cells = session.get("cells") or {}
            pending_ids = [
                int(k) for k, c in cells.items() if c.get("decision") == "pending"
            ]
            if pending_ids:
                raise ValueError(
                    f"Resolve all cells before commit (pending: {sorted(pending_ids)})"
                )
            queued = session.get("queued_saves") or {}
            run_type = session.get("run_type", "recalibration")
            completion_order = session.get("completion_order") or []
            saved_cells = {int(k): float(v) for k, v in queued.items()}
            self.calibration_review_session = None

        calibrated_at_local = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        try:
            from datetime import datetime
            calibrated_at_local = datetime.now().astimezone().isoformat(timespec="seconds")
        except Exception:
            pass

        if saved_cells:
            try:
                if (
                    run_type == "calibration"
                    and len(completion_order) == 18
                    and len(saved_cells) == 18
                ):
                    save_calibration(saved_cells, calibrated_at=calibrated_at_local)
                else:
                    update_calibration_for_cells(saved_cells, calibrated_at=calibrated_at_local)
            except Exception as e:
                raise ValueError(f"Failed to write calibration file: {e}") from e

        self._refresh_calibration_summary()
        summary = get_calibration_summary()
        payload = {
            "saved_cells": {str(k): float(v) for k, v in saved_cells.items()},
            "summary": summary,
        }
        try:
            self.socketio.emit("calibration_review_committed", payload)
            self.socketio.emit("calibration_status_update", summary)
            if saved_cells:
                self.emit_calibration_complete(summary)
        except Exception as e:
            print(f"Warning: failed to emit calibration_review_committed: {e}")

        if saved_cells:
            self.update_status(
                f"Calibration saved for {len(saved_cells)} cell(s)"
            )
        else:
            self.update_status("Calibration review complete — no cells saved")

        return payload

    def reset_experiment_review_pending(self) -> None:
        with self.control_lock:
            self._experiment_review_pending = {"completion_order": [], "cells": {}}

    @staticmethod
    def _is_partial_termination(reason: str) -> bool:
        return str(reason or "").strip().lower() in ("user_stop", "manual_terminate")

    def add_experiment_review_cell(
        self,
        cell_id: int,
        measurements: Optional[List[dict]] = None,
        termination_reason: str = "normal",
        is_partial: Optional[bool] = None,
        z_level_count: Optional[int] = None,
    ) -> None:
        """Queue a completed regular-run cell for post-run data review."""
        key = str(int(cell_id))
        term = str(termination_reason or "normal")
        if is_partial is None:
            is_partial = self._is_partial_termination(term)
        snapshot = []
        if measurements:
            for row in measurements:
                if not isinstance(row, dict):
                    continue
                snapshot.append({
                    "height": row.get("height"),
                    "rotational_drag": row.get("rotational_drag"),
                    "torque_percent": row.get("torque_percent"),
                    "rpm": row.get("rpm"),
                    "timestamp": row.get("timestamp"),
                })
        with self.control_lock:
            pending = self._experiment_review_pending
            if key not in pending["cells"]:
                pending["completion_order"].append(int(cell_id))
            pending["cells"][key] = {
                "cell_id": int(cell_id),
                "measurements": snapshot,
                "termination_reason": term,
                "is_partial": bool(is_partial),
                "z_level_count": int(z_level_count) if z_level_count is not None else 0,
            }

    def _snapshot_measurements_for_cell(self, cell_id: int) -> List[dict]:
        snapshot = []
        for row in self.measurement_data:
            if not isinstance(row, dict):
                continue
            try:
                if int(row.get("cell_id", -1)) != int(cell_id):
                    continue
            except (TypeError, ValueError):
                continue
            snapshot.append({
                "height": row.get("height"),
                "rotational_drag": row.get("rotational_drag"),
                "torque_percent": row.get("torque_percent"),
                "rpm": row.get("rpm"),
                "timestamp": row.get("timestamp"),
            })
        return snapshot

    @staticmethod
    def _cell_all_data_has_content(cell_data) -> bool:
        if not cell_data:
            return False
        if isinstance(cell_data, dict):
            return len(cell_data) > 0
        return True

    def sync_experiment_review_cells_from_run(
        self,
        all_data: Optional[Dict] = None,
        termination_by_cell: Optional[Dict[int, str]] = None,
        default_termination: str = "normal",
    ) -> None:
        """Queue cells that have structured all_data for post-run review."""
        from viscometry.run.export import count_z_levels

        all_data = all_data or {}
        termination_by_cell = termination_by_cell or {}
        cell_ids = set()
        for key in all_data.keys():
            try:
                cell_id = int(key)
            except (TypeError, ValueError):
                continue
            if self._cell_all_data_has_content(all_data.get(key)):
                cell_ids.add(cell_id)
        for cell_id in sorted(cell_ids):
            snapshot = self._snapshot_measurements_for_cell(cell_id)
            term = termination_by_cell.get(cell_id)
            if term is None:
                term = termination_by_cell.get(str(cell_id), default_termination)
            term_str = str(term or default_termination)
            self.add_experiment_review_cell(
                cell_id,
                snapshot,
                termination_reason=term_str,
                is_partial=self._is_partial_termination(term_str),
                z_level_count=count_z_levels(all_data, cell_id),
            )

    def set_experiment_review_run_context(
        self,
        all_data: Dict,
        timestamp: str,
        mode: str,
        experiment_name: str,
        termination_by_cell: Optional[Dict[int, str]] = None,
        completed_cells: Optional[List[int]] = None,
        partial_by_cell: Optional[Dict[str, bool]] = None,
        run_ended_early: bool = False,
        selected_cell_count: Optional[int] = None,
    ) -> None:
        """Stash run outputs until experiment review commit writes filtered CSV/history."""
        with self.control_lock:
            settings = {}
            for key, value in self.runtime_settings.items():
                if isinstance(value, list):
                    settings[key] = value[:]
                elif isinstance(value, dict):
                    settings[key] = dict(value)
                else:
                    settings[key] = value
            try:
                all_data_copy = copy.deepcopy(all_data) if all_data else {}
            except Exception as e:
                raise ValueError(f"Failed to stash experiment run data: {e}") from e
            term_map = {
                str(int(k)): str(v)
                for k, v in (termination_by_cell or {}).items()
            }
            partial_map = dict(partial_by_cell or {})
            if not partial_map:
                partial_map = {
                    k: self._is_partial_termination(v)
                    for k, v in term_map.items()
                }
            self._experiment_review_run_context = {
                "all_data": all_data_copy,
                "timestamp": str(timestamp),
                "mode": str(mode),
                "experiment_name": str(experiment_name or ""),
                "termination_by_cell": term_map,
                "completed_cells": [int(c) for c in (completed_cells or [])],
                "partial_by_cell": partial_map,
                "run_ended_early": bool(run_ended_early),
                "selected_cell_count": int(selected_cell_count) if selected_cell_count is not None else None,
                "run_start_ts": self.experiment_start_ts,
                "runtime_settings": settings,
                "predicted_viscosity_results": self._copy_predicted_viscosity_results_unlocked(),
                "characterization_results": self._copy_characterization_results_unlocked(),
                "discovery_results_by_cell": self._copy_discovery_results_by_cell_unlocked(),
                "timing_windows_by_cell": copy.deepcopy(self.timing_windows_by_cell or {}),
                "eta_prediction_frozen": copy.deepcopy(self.eta_prediction_frozen)
                if self.eta_prediction_frozen
                else None,
            }

    def _build_experiment_review_session_from_pending(self) -> Optional[dict]:
        with self.control_lock:
            pending = self._experiment_review_pending
            order = list(pending.get("completion_order") or [])
            raw_cells = pending.get("cells") or {}
            if not order or not raw_cells:
                return None
            cells_out = {}
            for cid in order:
                key = str(int(cid))
                entry = raw_cells.get(key)
                if not entry:
                    continue
                cells_out[key] = {
                    "cell_id": int(entry["cell_id"]),
                    "measurements": list(entry.get("measurements") or []),
                    "termination_reason": str(entry.get("termination_reason") or "normal"),
                    "is_partial": bool(entry.get("is_partial")),
                    "z_level_count": int(entry.get("z_level_count") or 0),
                    "decision": "pending",
                }
            if not cells_out:
                return None
            run_ended_early = False
            if self._experiment_review_run_context:
                run_ended_early = bool(
                    self._experiment_review_run_context.get("run_ended_early")
                )
            session = {
                "session_id": str(uuid.uuid4()),
                "completion_order": [int(c) for c in order if str(c) in cells_out],
                "cells": cells_out,
                "queued_saves": {},
                "run_ended_early": run_ended_early,
            }
            self.experiment_review_session = session
            self._experiment_review_pending = {"completion_order": [], "cells": {}}
            return self._public_experiment_review_session_locked()

    def _public_experiment_review_session_locked(self) -> Optional[dict]:
        session = self.experiment_review_session
        if not session:
            return None
        cells = {}
        for key, cell in (session.get("cells") or {}).items():
            cells[key] = dict(cell)
        run_ended_early = session.get("run_ended_early")
        if run_ended_early is None and self._experiment_review_run_context:
            run_ended_early = self._experiment_review_run_context.get("run_ended_early", False)
        runtime = (self._experiment_review_run_context or {}).get("runtime_settings") or {}
        raw_proceed = runtime.get("discovery_proceed_with_run", True)
        return {
            "session_id": session.get("session_id"),
            "completion_order": list(session.get("completion_order") or []),
            "cells": cells,
            "queued_saves": dict(session.get("queued_saves") or {}),
            "run_ended_early": bool(run_ended_early),
            "discovery_mode_enabled": bool(runtime.get("discovery_mode_enabled", False)),
            "discovery_proceed_with_run": True if raw_proceed is None else bool(raw_proceed),
            "discovery_results_by_cell": dict(
                (self._experiment_review_run_context or {}).get("discovery_results_by_cell") or {}
            ),
        }

    def get_experiment_review_session(self) -> Optional[dict]:
        with self.control_lock:
            return self._public_experiment_review_session_locked()

    def open_experiment_review_if_needed(self) -> bool:
        if self.has_pending_experiment_review():
            return True
        session = self._build_experiment_review_session_from_pending()
        if not session:
            return False
        try:
            self.socketio.emit("experiment_review_open", session)
            self.update_status("Review experiment data — Save or Discard each cell")
        except Exception as e:
            print(f"Warning: failed to emit experiment_review_open: {e}")
        return True

    def apply_experiment_review_decision(
        self,
        session_id: str,
        cell_id: int,
        action: str,
    ) -> dict:
        action_norm = str(action or "").strip().lower()
        if action_norm not in ("save", "discard"):
            raise ValueError("action must be 'save' or 'discard'")
        key = str(int(cell_id))
        with self.control_lock:
            session = self.experiment_review_session
            if not session or session.get("session_id") != session_id:
                raise ValueError("No active experiment review session")
            cells = session.get("cells") or {}
            if key not in cells:
                raise ValueError(f"Cell {cell_id} is not in the review session")
            cell = cells[key]
            if cell.get("decision") != "pending":
                raise ValueError(f"Cell {cell_id} was already resolved")
            if action_norm == "save":
                cell["decision"] = "saved"
                session.setdefault("queued_saves", {})[key] = True
            else:
                cell["decision"] = "discarded"
            public = self._public_experiment_review_session_locked()
        try:
            self.socketio.emit("experiment_review_update", public)
        except Exception as e:
            print(f"Warning: failed to emit experiment_review_update: {e}")
        return public

    def _normalize_characterization_mode(self, settings: Dict) -> str:
        from viscometry.rheology.viscosity import normalize_characterization_mode

        return normalize_characterization_mode(
            settings.get("characterization_mode"),
            legacy_enabled=settings.get("characterization_enabled"),
            viscosity_prediction_mode=settings.get("viscosity_prediction_mode"),
            predicted_viscosity_enabled=settings.get("predicted_viscosity_enabled"),
        )

    def _normalize_viscosity_prediction_mode(self, settings: Dict) -> str:
        from viscometry.rheology.viscosity import normalize_viscosity_prediction_mode

        return normalize_viscosity_prediction_mode(
            settings.get("viscosity_prediction_mode"),
            legacy_enabled=settings.get("predicted_viscosity_enabled"),
        )

    def _predicted_viscosity_has_data(self, pred_data: Dict) -> bool:
        if not isinstance(pred_data, dict):
            return False
        for rpm_map in pred_data.values():
            if isinstance(rpm_map, dict) and rpm_map:
                return True
        return False

    def _build_experiment_history_entry_from_review(
        self,
        session: dict,
        run_context: dict,
        saved_cell_ids: List[int],
    ) -> Optional[dict]:
        if not saved_cell_ids:
            return None
        from viscometry.run.export import extract_latest_points_from_all_data

        settings = dict(run_context.get("runtime_settings") or {})
        cells_sorted = sorted(int(c) for c in saved_cell_ids)
        termination_map = {}
        partial_flags = {}
        cells_dict = session.get("cells") or {}
        partial_by_cell = run_context.get("partial_by_cell") or {}
        for cell_id in cells_sorted:
            key = str(int(cell_id))
            entry = cells_dict.get(key) or {}
            term = str(
                entry.get("termination_reason")
                or (run_context.get("termination_by_cell") or {}).get(key)
                or "normal"
            )
            termination_map[key] = term
            is_partial = entry.get("is_partial")
            if is_partial is None:
                is_partial = partial_by_cell.get(key, self._is_partial_termination(term))
            partial_flags[key] = bool(is_partial)

        all_data = _coerce_all_data_keys(run_context.get("all_data") or {})
        filtered_all_data = {
            int(k): all_data[k]
            for k in all_data.keys()
            if int(k) in cells_sorted
        }
        run_data = extract_latest_points_from_all_data(
            filtered_all_data,
            cells_sorted,
            run_start_ts=run_context.get("run_start_ts"),
        )
        if not run_data:
            return None

        latest_by_key = {}
        for m in run_data:
            k = f"{m['cell_id']}|{float(m['height']):.3f}|{float(m['rpm']):.3f}"
            latest_by_key[k] = m

        rpms = sorted({float(m["rpm"]) for m in run_data})
        cell_durations = {}
        for cell_id in cells_sorted:
            pts = [
                m for m in run_data
                if int(m["cell_id"]) == int(cell_id)
            ]
            pts.sort(key=lambda x: float(x["timestamp"]))
            if len(pts) >= 2:
                start_ts = float(pts[0]["timestamp"])
                end_ts = float(pts[-1]["timestamp"])
                cell_durations[cell_id] = max(0.0, (end_ts - start_ts) * 1000.0)

        run_start_ts = run_context.get("run_start_ts")
        timestamps = [float(m["timestamp"]) for m in run_data if m.get("timestamp") is not None]
        earliest = float(run_start_ts) if run_start_ts is not None else (min(timestamps) if timestamps else None)
        latest = max(timestamps) if timestamps else None

        csv_header = (
            "timestamp,cell_id,height_mm,torque_percent,rotational_drag,rpm,cell_termination_method\n"
        )
        csv_rows = []
        for m in run_data:
            iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(m["timestamp"])))
            term = termination_map.get(str(int(m["cell_id"])), "normal")
            csv_rows.append(
                f"{iso},{m['cell_id']},{m['height']},{m['torque_percent']},"
                f"{m['rotational_drag']},{m['rpm']},{term}"
            )

        pred_all = run_context.get("predicted_viscosity_results") or {}
        pred_filtered = {}
        for cell_id in cells_sorted:
            key = str(int(cell_id))
            if key in pred_all:
                pred_filtered[key] = pred_all[key]

        char_all = run_context.get("characterization_results") or {}
        char_filtered = {}
        for cell_id in cells_sorted:
            key = str(int(cell_id))
            if key in char_all:
                char_filtered[key] = char_all[key]
        if not char_filtered and pred_filtered:
            char_filtered = pred_filtered

        pred_mode = self._normalize_viscosity_prediction_mode(settings)
        if pred_mode == "off" and self._predicted_viscosity_has_data(pred_filtered):
            pred_mode = "on"
        csv_prefix = _characterization_csv_prefix(char_filtered, settings)

        discovery_all = run_context.get("discovery_results_by_cell") or {}
        discovery_filtered = {}
        for cell_id in cells_sorted:
            key = str(int(cell_id))
            if key in discovery_all:
                discovery_filtered[key] = discovery_all[key]

        is_discovery = bool(settings.get("discovery_mode_enabled"))

        return {
            "id": _experiment_history_id_for_run(run_start_ts),
            "created_at": int(time.time() * 1000),
            "measurement_count": len(run_data),
            "cells": cells_sorted,
            "rpms": rpms,
            "settings": settings,
            "latestPerZ": list(latest_by_key.values()),
            "cellDurations": cell_durations,
            "runStartTsSec": earliest,
            "runEndTsSec": latest,
            "csv": csv_prefix + csv_header + "\n".join(csv_rows),
            "cell_termination_reasons": termination_map,
            "cell_partial_flags": partial_flags,
            "viscosity_prediction_mode": pred_mode,
            "predicted_viscosity": pred_filtered,
            "characterization": char_filtered,
            "run_type": "discovery" if is_discovery else "regular",
            "discovery_results": discovery_filtered,
        }

    def commit_experiment_review(self, session_id: str) -> dict:
        with self.control_lock:
            session = self.experiment_review_session
            if not session or session.get("session_id") != session_id:
                raise ValueError("No active experiment review session")
            cells = session.get("cells") or {}
            pending_ids = [
                int(k) for k, c in cells.items() if c.get("decision") == "pending"
            ]
            if pending_ids:
                raise ValueError(
                    f"Resolve all cells before commit (pending: {sorted(pending_ids)})"
                )
            queued = session.get("queued_saves") or {}
            saved_cell_ids = sorted(int(k) for k in queued.keys())
            run_context = copy.deepcopy(self._experiment_review_run_context or {})
            session_copy = {
                "session_id": session.get("session_id"),
                "completion_order": list(session.get("completion_order") or []),
                "cells": {k: dict(v) for k, v in cells.items()},
                "queued_saves": dict(queued),
            }

        csv_filename = None
        experiment_entry = None
        partial_csv_path = None
        try:
            if saved_cell_ids and run_context:
                all_data = run_context.get("all_data") or {}
                filtered_all_data = _coerce_all_data_keys({
                    int(k): all_data[k]
                    for k in all_data.keys()
                    if int(k) in saved_cell_ids
                })
                if filtered_all_data:
                    from viscometry.run.export import (
                        maybe_save_timeseries_data,
                        save_dynamic_analysis_data,
                    )
                    term_map = {
                        int(k): str(v)
                        for k, v in (run_context.get("termination_by_cell") or {}).items()
                        if int(k) in saved_cell_ids
                    }
                    csv_filename = save_dynamic_analysis_data(
                        filtered_all_data,
                        run_context.get("timestamp", ""),
                        run_context.get("mode", "custom"),
                        run_context.get("experiment_name", ""),
                        termination_by_cell=term_map,
                        partial=bool(run_context.get("run_ended_early")),
                        completed_cells=run_context.get("completed_cells"),
                    )
                    partial_csv_path = csv_filename
                    runtime_settings = run_context.get("runtime_settings") or {}
                    timeseries_path = maybe_save_timeseries_data(
                        filtered_all_data,
                        run_context.get("timestamp", ""),
                        run_context.get("mode", "custom"),
                        run_context.get("experiment_name", ""),
                        termination_by_cell=term_map,
                        partial=bool(run_context.get("run_ended_early")),
                        completed_cells=run_context.get("completed_cells"),
                        save_all=bool(runtime_settings.get("save_all_sample_data", False)),
                    )
                    if timeseries_path:
                        print(f"Timeseries CSV saved: {timeseries_path}")
                experiment_entry = self._build_experiment_history_entry_from_review(
                    session_copy, run_context, saved_cell_ids
                )
                if experiment_entry:
                    if csv_filename:
                        experiment_entry["csv_filename"] = csv_filename
                    self.add_experiment_history_entry(experiment_entry)
                    try:
                        self._append_timing_training_from_commit(experiment_entry, run_context)
                    except Exception as timing_exc:
                        print(f"Warning: timing training append failed ({timing_exc})")
        except Exception as e:
            if partial_csv_path and os.path.isfile(partial_csv_path):
                try:
                    os.remove(partial_csv_path)
                except OSError:
                    pass
            raise ValueError(f"Failed to write experiment CSV: {e}") from e

        with self.control_lock:
            if (
                self.experiment_review_session
                and self.experiment_review_session.get("session_id") == session_id
            ):
                self.experiment_review_session = None
                self._experiment_review_run_context = None

        payload = {
            "saved_cells": [int(c) for c in saved_cell_ids],
            "experiment": experiment_entry,
            "csv_filename": csv_filename,
        }
        try:
            self.socketio.emit("experiment_review_committed", payload)
        except Exception as e:
            print(f"Warning: failed to emit experiment_review_committed: {e}")

        if saved_cell_ids:
            self.update_status(
                f"Experiment data saved for {len(saved_cell_ids)} cell(s)"
            )
        else:
            self.update_status("Experiment review complete — no cells saved")

        return payload

    def get_runtime_settings(self) -> Dict:
        """Get a copy of the current runtime settings."""
        with self.control_lock:
            settings = {}
            for key, value in self.runtime_settings.items():
                try:
                    if isinstance(value, list):
                        settings[key] = value[:]  # Shallow copy of list
                    elif isinstance(value, dict):
                        settings[key] = dict(value)  # Shallow copy of dict
                    else:
                        settings[key] = value  # Direct assignment for primitives
                except Exception as e:
                    print(f"Warning: Failed to copy runtime setting '{key}': {e}")
                    settings[key] = value  # Fallback to direct assignment
            return settings

    @staticmethod
    def _calibration_safe_runtime_overrides() -> Dict:
        """Settings forced during full calibration and individual recalibration runs."""
        return {
            'feedback_control_enabled': True,
            'smart_early_exit_enabled': False,
            'fail_safe_enabled': False,
            'low_torque_liquid_contact_skip_enabled': False,
            'viscosity_prediction_mode': 'off',
            'predicted_viscosity_enabled': False,
        }

    def update_runtime_settings(self, settings: Dict) -> Dict:
        """Update runtime settings from UI input."""
        normalized = self.get_runtime_settings()

        def parse_float_list(value):
            if isinstance(value, list):
                return [float(item) for item in value]
            if isinstance(value, str):
                items = [part.strip() for part in value.split(',') if part.strip()]
                return [float(item) for item in items]
            return normalized.get('test_rpms', [0.8])

        def parse_int_list(value):
            if isinstance(value, list):
                return [int(item) for item in value]
            if isinstance(value, str):
                items = [part.strip() for part in value.split(',') if part.strip()]
                return [int(item) for item in items]
            return []

        with self.control_lock:
            if 'experiment_name' in settings:
                normalized['experiment_name'] = str(settings.get('experiment_name') or '').strip()
            if 'testing_mode' in settings and settings['testing_mode']:
                normalized['testing_mode'] = str(settings['testing_mode'])
            if 'selected_rows' in settings:
                rows = parse_int_list(settings['selected_rows'])
                normalized['selected_rows'] = rows or normalized['selected_rows']
            if 'selected_cells' in settings:
                cells = parse_int_list(settings['selected_cells'])
                normalized['selected_cells'] = cells or normalized['selected_cells']
            if 'lids_on_cells' in settings:
                lids = [
                    cell for cell in parse_int_list(settings['lids_on_cells'])
                    if 1 <= cell <= 18
                ]
                normalized['lids_on_cells'] = sorted(set(lids))
            if 'test_rpms' in settings:
                rpms = parse_float_list(settings['test_rpms'])
                if rpms:
                    normalized['test_rpms'] = rpms
            if 'cell_rpm_map' in settings:
                raw_map = settings['cell_rpm_map']
                if isinstance(raw_map, dict):
                    parsed_map = {}
                    for cell_key, rpm_val in raw_map.items():
                        # Normalise key to string
                        str_key = str(cell_key)
                        # rpm_val may be a list, a comma-string, or a single number
                        if isinstance(rpm_val, list):
                            rpms = [float(r) for r in rpm_val if str(r).strip()]
                        elif isinstance(rpm_val, str):
                            rpms = [float(r.strip()) for r in rpm_val.split(',') if r.strip()]
                        else:
                            rpms = [float(rpm_val)]
                        if rpms:
                            parsed_map[str_key] = rpms
                    normalized['cell_rpm_map'] = parsed_map
                else:
                    normalized['cell_rpm_map'] = {}
            if 'cell_content_map' in settings:
                raw_content_map = settings['cell_content_map']
                if isinstance(raw_content_map, dict):
                    parsed_content_map = {}
                    for cell_key, content_value in raw_content_map.items():
                        str_key = str(cell_key)
                        label = str(content_value or '').strip()
                        if label:
                            parsed_content_map[str_key] = label
                    normalized['cell_content_map'] = parsed_content_map
                else:
                    normalized['cell_content_map'] = {}
            float_keys = {
                'z_step_size', 'measurement_duration', 'sample_interval', 'dwell_seconds',
                'inter_rpm_pause', 'hit_point_confidence_threshold', 'torque_break_threshold',
                'smart_cv_threshold',
                'r2_drag_min', 'r2_cv_min', 'r2_slope_min',
                'weight_2nd_deriv_drag', 'weight_2nd_deriv_cv', 'weight_2nd_deriv_slope',
                'weight_r2_drag', 'weight_r2_cv', 'weight_r2_slope',
                'baseline_z_threshold',
            }
            int_keys = {'min_data_points_for_trend', 'baseline_n_calibration', 'smart_window_size'}
            for key in [
                'z_step_size', 'measurement_duration', 'sample_interval', 'dwell_seconds',
                'inter_rpm_pause', 'min_data_points_for_trend',
                'smart_cv_threshold', 'smart_window_size',
                'r2_drag_min', 'r2_cv_min', 'r2_slope_min', 'hit_point_confidence_threshold',
                'torque_break_threshold',
                'weight_2nd_deriv_drag', 'weight_2nd_deriv_cv', 'weight_2nd_deriv_slope',
                'weight_r2_drag', 'weight_r2_cv', 'weight_r2_slope',
                'baseline_n_calibration', 'baseline_z_threshold',
            ]:
                if key in settings and settings[key] not in (None, ''):
                    if key in float_keys:
                        normalized[key] = float(settings[key])
                    else:
                        normalized[key] = int(settings[key])
            if 'feedback_control_enabled' in settings:
                normalized['feedback_control_enabled'] = bool(settings['feedback_control_enabled'])
            if 'smart_early_exit_enabled' in settings:
                normalized['smart_early_exit_enabled'] = bool(settings['smart_early_exit_enabled'])
            if 'fail_safe_enabled' in settings:
                normalized['fail_safe_enabled'] = bool(settings['fail_safe_enabled'])
            if 'vote_hit_enabled' in settings:
                normalized['vote_hit_enabled'] = bool(settings['vote_hit_enabled'])
            from viscometry.rheology.viscosity import normalize_viscosity_prediction_mode

            normalized['viscosity_prediction_mode'] = normalize_viscosity_prediction_mode(
                settings.get('viscosity_prediction_mode'),
                legacy_enabled=settings.get('predicted_viscosity_enabled'),
            )
            from viscometry.rheology.viscosity import normalize_characterization_mode

            normalized['characterization_mode'] = normalize_characterization_mode(
                settings.get('characterization_mode'),
                legacy_enabled=settings.get('characterization_enabled'),
                viscosity_prediction_mode=settings.get('viscosity_prediction_mode'),
                predicted_viscosity_enabled=settings.get('predicted_viscosity_enabled'),
            )
            if normalized['characterization_mode'] == 'on':
                normalized['viscosity_prediction_mode'] = 'on'
            if 'characterization_enabled' in settings:
                normalized['characterization_enabled'] = bool(settings['characterization_enabled'])
            if 'predicted_viscosity_enabled' in settings:
                normalized['predicted_viscosity_enabled'] = bool(
                    settings['predicted_viscosity_enabled']
                )
            if 'low_torque_liquid_contact_skip_enabled' in settings:
                normalized['low_torque_liquid_contact_skip_enabled'] = bool(
                    settings['low_torque_liquid_contact_skip_enabled']
                )
            if 'low_torque_liquid_contact_threshold_pct' in settings and settings['low_torque_liquid_contact_threshold_pct'] not in (None, ''):
                normalized['low_torque_liquid_contact_threshold_pct'] = float(
                    settings['low_torque_liquid_contact_threshold_pct']
                )
            if 'save_all_sample_data' in settings:
                normalized['save_all_sample_data'] = bool(settings['save_all_sample_data'])
            if 'z_start_offset_mm' in settings and settings['z_start_offset_mm'] not in (None, ''):
                try:
                    offset = float(settings['z_start_offset_mm'])
                    if not (-1.0 <= offset <= 3.0):
                        offset = 0.4
                    normalized['z_start_offset_mm'] = offset
                except (TypeError, ValueError):
                    normalized['z_start_offset_mm'] = 0.4
            if 'discovery_mode_enabled' in settings:
                normalized['discovery_mode_enabled'] = bool(settings['discovery_mode_enabled'])
            if 'screening_enabled' in settings:
                screening_on = bool(settings['screening_enabled'])
                normalized['screening_enabled'] = screening_on
                normalized['discovery_mode_enabled'] = screening_on
            if 'max_screening_rpms' in settings and settings['max_screening_rpms'] not in (None, ''):
                try:
                    cap = int(settings['max_screening_rpms'])
                except (TypeError, ValueError):
                    cap = 6
                normalized['max_screening_rpms'] = max(1, min(15, cap))
            if 'discovery_probe_duration_s' in settings and settings['discovery_probe_duration_s'] not in (None, ''):
                try:
                    normalized['discovery_probe_duration_s'] = max(
                        5.0, float(settings['discovery_probe_duration_s'])
                    )
                except (TypeError, ValueError):
                    normalized['discovery_probe_duration_s'] = 60.0
            if 'discovery_duck_torque_pct' in settings and settings['discovery_duck_torque_pct'] not in (None, ''):
                try:
                    duck_pct = float(settings['discovery_duck_torque_pct'])
                    normalized['discovery_duck_torque_pct'] = max(1.0, min(100.0, duck_pct))
                except (TypeError, ValueError):
                    normalized['discovery_duck_torque_pct'] = 80.0
            if 'discovery_duck_recovery_enabled' in settings:
                normalized['discovery_duck_recovery_enabled'] = bool(settings['discovery_duck_recovery_enabled'])
            if 'discovery_duck_recovery_target_pct' in settings and settings['discovery_duck_recovery_target_pct'] not in (None, ''):
                try:
                    target_pct = float(settings['discovery_duck_recovery_target_pct'])
                    normalized['discovery_duck_recovery_target_pct'] = max(1.0, min(50.0, target_pct))
                except (TypeError, ValueError):
                    normalized['discovery_duck_recovery_target_pct'] = 10.0
            if 'discovery_duck_recovery_timeout_s' in settings and settings['discovery_duck_recovery_timeout_s'] not in (None, ''):
                try:
                    rec_timeout = float(settings['discovery_duck_recovery_timeout_s'])
                    normalized['discovery_duck_recovery_timeout_s'] = max(5.0, min(300.0, rec_timeout))
                except (TypeError, ValueError):
                    normalized['discovery_duck_recovery_timeout_s'] = 90.0
            if 'discovery_duck_recovery_plateau_rate' in settings and settings['discovery_duck_recovery_plateau_rate'] not in (None, ''):
                try:
                    plat_rate = float(settings['discovery_duck_recovery_plateau_rate'])
                    normalized['discovery_duck_recovery_plateau_rate'] = max(0.001, min(2.0, plat_rate))
                except (TypeError, ValueError):
                    normalized['discovery_duck_recovery_plateau_rate'] = 0.1
            if 'discovery_proceed_with_run' in settings:
                normalized['discovery_proceed_with_run'] = bool(settings['discovery_proceed_with_run'])
            if 'discovery_handoff_pause_s' in settings and settings['discovery_handoff_pause_s'] not in (None, ''):
                try:
                    normalized['discovery_handoff_pause_s'] = max(
                        0.0, float(settings['discovery_handoff_pause_s'])
                    )
                except (TypeError, ValueError):
                    normalized['discovery_handoff_pause_s'] = 10.0
            if 'discovery_eta_guess_map' in settings:
                raw_eta = settings['discovery_eta_guess_map']
                if isinstance(raw_eta, dict):
                    parsed_eta: Dict[str, Optional[float]] = {}
                    for cell_key, eta_val in raw_eta.items():
                        try:
                            str_key = str(int(cell_key))
                        except Exception:
                            continue
                        if eta_val in (None, ''):
                            parsed_eta[str_key] = None
                            continue
                        try:
                            parsed_eta[str_key] = float(eta_val)
                        except (TypeError, ValueError):
                            continue
                    normalized['discovery_eta_guess_map'] = parsed_eta
                else:
                    normalized['discovery_eta_guess_map'] = {}
            if 'calibration_mode' in settings:
                normalized['calibration_mode'] = bool(settings['calibration_mode'])
            if 'recalibrate_individual_cells' in settings:
                normalized['recalibrate_individual_cells'] = bool(settings['recalibrate_individual_cells'])
            if 'recalibration_ignore_max_z_travel' in settings:
                normalized['recalibration_ignore_max_z_travel'] = bool(
                    settings['recalibration_ignore_max_z_travel']
                )
            if 'recalibration_cells' in settings:
                raw_cells = settings['recalibration_cells']
                if isinstance(raw_cells, dict):
                    parsed_cells = {}
                    for cell_key, starting_z in raw_cells.items():
                        try:
                            normalized_key = str(int(cell_key))
                        except Exception:
                            continue
                        if starting_z in (None, ''):
                            parsed_cells[normalized_key] = None
                        else:
                            try:
                                parsed_cells[normalized_key] = float(starting_z)
                            except Exception:
                                parsed_cells[normalized_key] = None
                    normalized['recalibration_cells'] = parsed_cells
                else:
                    normalized['recalibration_cells'] = {}

            self.runtime_settings = normalized
            # Mirror calibration_mode into instance state
            try:
                self.calibration_mode = bool(normalized.get('calibration_mode', False))
            except Exception:
                self.calibration_mode = False

        return self.get_runtime_settings()

    def _refresh_calibration_summary(self):
        """Re-read calibration file and cache the summary."""
        try:
            self._calibration_summary = get_calibration_summary()
        except Exception as e:
            print(f"Warning: failed to read calibration summary: {e}")
            self._calibration_summary = {
                "is_calibrated": False,
                "calibrated_at": None,
                "cell_count": 0,
                "cell_calibrated_at": {},
                "cells": {}
            }

    def emit_calibration_complete(self, summary: dict):
        """Broadcast calibration completion to all connected clients."""
        try:
            self._calibration_summary = summary
            self.socketio.emit('calibration_complete', summary)
        except Exception as e:
            print(f"Warning: failed to emit calibration complete: {e}")

    @staticmethod
    def _regular_run_mode_clear_payload() -> dict:
        """Runtime flags cleared so a normal run cannot inherit calibration/recalibration."""
        return {
            'calibration_mode': False,
            'recalibrate_individual_cells': False,
            'recalibration_cells': {},
            'recalibration_ignore_max_z_travel': False,
            'discovery_mode_enabled': False,
            'screening_enabled': False,
        }

    def _validate_lids_on_for_start(self, selected_cells: List[int]) -> None:
        """Block start when a selected cell is marked lid-on but not park-ready."""
        lids = [
            int(cell)
            for cell in (self.runtime_settings.get('lids_on_cells') or [])
            if str(cell).strip()
        ]
        relevant = sorted({cell for cell in lids if cell in selected_cells})
        if not relevant:
            return
        from viscometry.lid.run_ops import readiness_for_cells

        report = readiness_for_cells(relevant)
        not_ready = report.get('not_ready') or []
        if not_ready:
            raise ValueError(
                "Lid pickup is marked for cell(s) "
                f"{', '.join(str(c) for c in not_ready)}, but lid teach is incomplete "
                "(need cell-1 poses and dock for each)."
            )

    def broadcast_lid_update(self) -> None:
        """Push lid-on markers and pickup phase to connected clients."""
        runtime = self.get_runtime_settings()
        payload = {
            'lids_on_cells': list((runtime or {}).get('lids_on_cells') or []),
            'lid_phase': self.lid_phase,
            'lid_phase_cell': self.lid_phase_cell,
        }
        try:
            self.socketio.emit('lid_update', payload)
        except Exception as exc:
            print(f"Warning: lid_update emit failed ({exc})")

    def set_lid_phase(self, phase: Optional[str], cell: Optional[int] = None) -> None:
        self.lid_phase = phase
        self.lid_phase_cell = int(cell) if cell is not None else None
        self.broadcast_lid_update()

    def clear_lid_on_cell(self, cell: int) -> None:
        """Clear the session lid-on marker after a successful park."""
        try:
            cell_id = int(cell)
        except (TypeError, ValueError):
            return
        with self.control_lock:
            lids = [
                int(item)
                for item in (self.runtime_settings.get('lids_on_cells') or [])
                if str(item).strip()
            ]
            self.runtime_settings['lids_on_cells'] = sorted({c for c in lids if c != cell_id})
        self.broadcast_lid_update()

    def _validate_discovery_cells(self, selected_cells: List[int]) -> None:
        """Raise ValueError if any cell lacks Z calibration."""
        summary = get_calibration_summary()
        calibrated = summary.get('cells', {}) if isinstance(summary, dict) else {}
        if not isinstance(calibrated, dict):
            calibrated = {}
        missing = [c for c in selected_cells if str(int(c)) not in calibrated]
        if missing:
            raise ValueError(
                f"Discovery requires calibrated cells only. Not calibrated: {sorted(missing)}"
            )

    def _parse_selected_cells_from_payload(self, payload: dict) -> List[int]:
        raw = payload.get('selected_cells', self.runtime_settings.get('selected_cells', []))
        if isinstance(raw, str):
            parts = [p.strip() for p in raw.split(',') if p.strip()]
            cells = [int(p) for p in parts]
        elif isinstance(raw, list):
            cells = [int(c) for c in raw]
        else:
            cells = []
        return sorted({c for c in cells if 1 <= c <= 18})

    def _start_discovery_run(self, payload: Optional[dict] = None) -> None:
        """Apply settings for a Discovery Mode run and queue start."""
        body = dict(payload or {})
        selected = self._parse_selected_cells_from_payload(body)
        if not selected:
            raise ValueError('Discovery run requires at least one selected cell')
        self._validate_discovery_cells(selected)

        try:
            from viscometry.discovery.mode import load_discovery_config

            dcfg = load_discovery_config()
            z_offset = float(dcfg.hit_point_offset_mm)
        except Exception:
            z_offset = 0.4

        merged = {
            **body,
            **self._regular_run_mode_clear_payload(),
            'discovery_mode_enabled': True,
            'screening_enabled': True,
            'discovery_proceed_with_run': True,
            'max_screening_rpms': body.get('max_screening_rpms', 6),
            'testing_mode': 'custom',
            'selected_cells': selected,
            'low_torque_liquid_contact_skip_enabled': False,
            'z_start_offset_mm': z_offset,
        }
        self.update_runtime_settings(merged)
        self._validate_lids_on_for_start(selected)
        self.request_start()

    def _start_regular_run(self, payload: Optional[dict] = None) -> None:
        """Apply settings for a normal (non-calibration) run and queue start."""
        merged = {**(payload or {}), **self._regular_run_mode_clear_payload()}
        self.update_runtime_settings(merged)
        selected = self._parse_selected_cells_from_payload(self.get_runtime_settings())
        self._validate_lids_on_for_start(selected)
        self.request_start()

    def _clear_persisted_calibration_run_flags(self) -> None:
        """Drop calibration/recalibration mode from persisted runtime settings."""
        self.update_runtime_settings(self._regular_run_mode_clear_payload())

    def _lid_response(self, action):
        try:
            return jsonify(action())
        except LidToolError as exc:
            status = self.lid_tool.status()
            status['busy'] = False
            return jsonify({'ok': False, 'error': str(exc), 'lid': status}), exc.status_code
        except Exception as exc:
            print(f"Error in lid tool request: {exc}")
            return jsonify({'ok': False, 'error': str(exc)}), 500

    def _wash_trial_response(self, action):
        try:
            return jsonify(action())
        except WashTrialError as exc:
            status = self.wash_trial.status()
            status['busy'] = False
            return jsonify({
                'ok': False,
                'error': str(exc),
                'wash_trial': status,
            }), exc.status_code
        except Exception as exc:
            print(f"Error in wash trial request: {exc}")
            return jsonify({'ok': False, 'error': str(exc)}), 500

    def request_start(self):
        """Mark that the experiment should start."""
        self._reject_start_if_review_pending()
        if getattr(self, 'lid_tool', None) is not None and self.lid_tool.busy:
            self.lid_tool.request_stop()
            raise ValueError('Lid tool is still moving. Wait until it stops before starting a run.')
        if getattr(self, 'wash_trial', None) is not None and self.wash_trial.busy:
            self.wash_trial.request_stop()
            raise ValueError('Wash trial is still running. Wait until it stops before starting a run.')
        try:
            self.stop_all_testing_devices()
        except Exception:
            pass
        self._disconnect_testing_session()
        self.stop_requested_event.clear()
        self.clear_terminate_current_cell_request()
        self.experiment_start_ts = time.time()
        self.current_cell_start_ts = None
        self.completed_cells = []
        self.timing_windows_by_cell = {}
        self._eta_n_rpms_override = None
        self._eta_mu_cp_override = None
        self.eta_phase = None
        self.start_requested_event.set()
        try:
            runtime = self.get_runtime_settings()
            if bool(runtime.get("discovery_mode_enabled")):
                self.eta_phase = "probing"
            else:
                self.eta_phase = "measuring"
            self._refresh_eta_prediction(freeze=True)
        except Exception as exc:
            print(f"Warning: ETA prediction failed at start ({exc})")
        self.socketio.emit('experiment_start', {
            'start_ts': self.experiment_start_ts,
            **self._eta_status_fields(),
        })
        self.broadcast_calibration_mode()
        self.broadcast_discovery_mode()

    def broadcast_calibration_mode(self):
        """Broadcast current calibration mode to all connected clients."""
        runtime = self.get_runtime_settings()
        recalibration_cells = runtime.get('recalibration_cells') if isinstance(runtime, dict) else {}
        recalibration_target_count = len(recalibration_cells) if isinstance(recalibration_cells, dict) else 0
        recalibration_mode_active = bool(self.calibration_mode and runtime.get('recalibrate_individual_cells', False))
        self.socketio.emit('calibration_mode_update', {
            'calibration_mode': self.calibration_mode,
            'completed_cells': self.completed_cells,
            'recalibration_mode_active': recalibration_mode_active,
            'recalibration_target_count': recalibration_target_count,
        })

    def broadcast_discovery_mode(self):
        """Broadcast current Discovery Mode state to all connected clients."""
        runtime = self.get_runtime_settings()
        discovery_enabled = bool((runtime or {}).get('discovery_mode_enabled', False))
        discovery_mode_active = bool(self.is_running and discovery_enabled)
        self.socketio.emit('discovery_mode_update', {
            'discovery_mode_active': discovery_mode_active,
            'discovery_results_by_cell': self._copy_discovery_results_by_cell(),
        })

    def request_stop(self):
        """Mark that the experiment should stop."""
        self.stop_requested_event.set()
        self.clear_terminate_current_cell_request()
        self.set_running_state(False)
        self.calibration_mode = False
        self._clear_persisted_calibration_run_flags()
        self.broadcast_calibration_mode()
        self.broadcast_discovery_mode()

    def wait_for_start_command(self, poll_interval=0.2):
        """Block until a start request is received from the web UI."""
        while not self.start_requested_event.is_set():
            if self.stop_requested_event.is_set():
                return False
            time.sleep(poll_interval)
        return True

    def consume_start_command(self):
        """Clear the start request after the run begins."""
        self.start_requested_event.clear()

    def should_stop(self) -> bool:
        """Return True when the UI has requested shutdown."""
        return self.stop_requested_event.is_set()

    def request_terminate_current_cell(self):
        """Queue a latched manual terminate request for current cell."""
        self.terminate_current_cell_requested_event.set()
        self.socketio.emit('manual_terminate_current_cell_update', {'requested': True})

    def should_terminate_current_cell(self) -> bool:
        """Return True if manual terminate current cell was requested."""
        return self.terminate_current_cell_requested_event.is_set()

    def clear_terminate_current_cell_request(self):
        """Clear queued manual terminate current cell request."""
        self.terminate_current_cell_requested_event.clear()
        self.socketio.emit('manual_terminate_current_cell_update', {'requested': False})

    def clear_stop_request(self):
        """Clear any pending stop request."""
        self.stop_requested_event.clear()
        
    def update_position(self, x: Optional[float] = None, y: Optional[float] = None, z: Optional[float] = None):
        """Update viscometer position"""
        if x is not None:
            self.current_position['x'] = x
        if y is not None:
            self.current_position['y'] = y
        if z is not None:
            self.current_position['z'] = z
            
        # Emit update to connected clients
        self.socketio.emit('position_update', self.current_position)
        
    def update_status(self, message: str):
        """Update status message"""
        self.status_message = message
        self.socketio.emit('status_update', {'status_message': message})
        
    def set_current_cell(self, cell_id: int):
        """Set the currently active cell"""
        self.current_cell = cell_id
        self.current_cell_start_ts = time.time() if cell_id is not None else None
        self.socketio.emit('cell_update', {'current_cell': cell_id})

    def add_completed_cell(self, cell_id: int, termination_reason: str = "normal"):
        """Track a cell as fully completed (including wash) for refresh-safe progress."""
        try:
            normalized = int(cell_id)
        except (TypeError, ValueError):
            return
        if normalized not in self.completed_cells:
            self.completed_cells.append(normalized)
        self.cell_termination_reasons[normalized] = str(termination_reason or "normal")
        try:
            self._refresh_eta_prediction(freeze=False)
        except Exception as exc:
            print(f"Warning: ETA refresh after cell complete failed ({exc})")
        runtime = self.get_runtime_settings()
        recalibration_cells = runtime.get('recalibration_cells') if isinstance(runtime, dict) else {}
        recalibration_target_count = len(recalibration_cells) if isinstance(recalibration_cells, dict) else 0
        recalibration_mode_active = bool(self.calibration_mode and runtime.get('recalibrate_individual_cells', False))
        self.socketio.emit('completed_cells_update', {
            'completed_cells': self.completed_cells,
            'cell_termination_reasons': self.cell_termination_reasons,
            'recalibration_mode_active': recalibration_mode_active,
            'recalibration_target_count': recalibration_target_count,
            **self._eta_status_fields(),
        })
        
    def set_current_rpm(self, rpm: float):
        """Set current RPM"""
        self.current_rpm = rpm
        self.socketio.emit('rpm_update', {'current_rpm': rpm})

    def set_instrument_status(self, cnc=None, viscometer=None, pump=None):
        if cnc is not None:
            self.instrument_status['cnc'] = bool(cnc)
        if viscometer is not None:
            self.instrument_status['viscometer'] = bool(viscometer)
        if pump is not None:
            self.instrument_status['pump'] = bool(pump)
        self.socketio.emit('instrument_status_update', self.instrument_status)

    def update_live_torque(self, torque_percent: float, rpm: float, elapsed: float):
        """Broadcast the most recent raw torque reading to connected clients."""
        self.current_torque_percent = torque_percent
        self.socketio.emit('torque_update', {
            'torque_percent': torque_percent,
            'rpm': rpm,
            'elapsed': elapsed,
        })

    def set_current_z(self, z: float):
        """Broadcast the Z-height currently under active measurement."""
        self.current_z_measuring = z
        self.socketio.emit('z_update', {'current_z': z})

    def emit_feedback_metrics(
        self, rpm: float,
        second_derivative_drag, second_derivative_cv, second_derivative_slope,
        trend_r_squared: float,
        moving_r2_cv, moving_r2_slope,
        hit_confidence: float, hit_detected: bool, fail_safe_active: bool,
        drag_sd2_calibrated: bool, cv_sd2_calibrated: bool, slope_sd2_calibrated: bool
    ):
        """Emit latest feedback controller metrics for a single RPM to the sidebar."""
        self.socketio.emit('feedback_metrics_update', {
            'rpm': rpm,
            'second_derivative_drag': second_derivative_drag,
            'second_derivative_cv': second_derivative_cv,
            'second_derivative_slope': second_derivative_slope,
            'trend_r_squared': trend_r_squared,
            'moving_r2_cv': moving_r2_cv,
            'moving_r2_slope': moving_r2_slope,
            'hit_confidence': hit_confidence,
            'hit_detected': hit_detected,
            'fail_safe_active': bool(fail_safe_active),
            'drag_sd2_calibrated': drag_sd2_calibrated,
            'cv_sd2_calibrated': cv_sd2_calibrated,
            'slope_sd2_calibrated': slope_sd2_calibrated,
        })

    def _copy_predicted_viscosity_results_unlocked(self) -> Dict:
        return json.loads(json.dumps(self.predicted_viscosity_results))

    def _copy_predicted_viscosity_results(self) -> Dict:
        with self.control_lock:
            return self._copy_predicted_viscosity_results_unlocked()

    def _copy_characterization_results_unlocked(self) -> Dict:
        return json.loads(json.dumps(self.characterization_results))

    def _copy_characterization_results(self) -> Dict:
        with self.control_lock:
            return self._copy_characterization_results_unlocked()

    def _copy_discovery_results_by_cell_unlocked(self) -> Dict:
        try:
            return copy.deepcopy(self.discovery_results_by_cell)
        except Exception:
            return dict(self.discovery_results_by_cell)

    def _copy_discovery_results_by_cell(self) -> Dict:
        with self.control_lock:
            return self._copy_discovery_results_by_cell_unlocked()

    def clear_run_data(self):
        """Clear the current run's dashboard data and notify connected clients."""
        self.reset_calibration_review_pending()
        self.reset_experiment_review_pending()
        self._experiment_review_run_context = None
        with self.control_lock:
            self.measurement_data = []
            self.current_cell = None
            self.current_rpm = 0
            self.current_torque_percent = 0.0
            self.current_z_measuring = None
            self.current_cell_start_ts = None
            self.completed_cells = []
            self.cell_termination_reasons = {}
            self.predicted_viscosity_results = {}
            self.characterization_results = {}
            self.discovery_results_by_cell = {}
            self.rpm_torque_status_by_cell = {}
        self.clear_terminate_current_cell_request()
        self.socketio.emit('clear_dashboard')

    def emit_rpm_torque_status(
        self,
        cell_id: int,
        cell_rpms: List[float],
        dropped_torque_rpms: set,
    ) -> None:
        """Broadcast per-RPM active/dropped status for the live drag sidebar."""
        statuses: Dict[str, str] = {}
        for rpm in cell_rpms:
            key = f"{float(rpm):.3f}"
            statuses[key] = "dropped" if rpm in dropped_torque_rpms else "active"
        payload = {
            "cell_id": int(cell_id),
            "statuses": statuses,
        }
        with self.control_lock:
            self.rpm_torque_status_by_cell[int(cell_id)] = dict(statuses)
        self.socketio.emit("rpm_torque_status_update", payload)

    def emit_predicted_viscosity(self, cell_id: int, rpm: float, result: Dict):
        """Store and broadcast predicted viscosity for one cell/RPM."""
        try:
            cell_key = str(int(cell_id))
            rpm_key = str(float(rpm))
            payload = dict(result) if isinstance(result, dict) else {}
            payload['cell_id'] = int(cell_id)
            payload['rpm'] = float(rpm)
            with self.control_lock:
                if cell_key not in self.predicted_viscosity_results:
                    self.predicted_viscosity_results[cell_key] = {}
                self.predicted_viscosity_results[cell_key][rpm_key] = payload
            self.socketio.emit('predicted_viscosity_update', payload)
        except Exception as e:
            print(f"Warning: Failed to emit predicted viscosity: {e}")

    def emit_predicted_viscosity_summary(self, cell_id: int, summary: Dict):
        """Store and broadcast cell-level rheology summary."""
        try:
            from viscometry.rheology.live_adapter import SUMMARY_KEY

            cell_key = str(int(cell_id))
            payload = dict(summary) if isinstance(summary, dict) else {}
            payload['cell_id'] = int(cell_id)
            with self.control_lock:
                if cell_key not in self.predicted_viscosity_results:
                    self.predicted_viscosity_results[cell_key] = {}
                self.predicted_viscosity_results[cell_key][SUMMARY_KEY] = payload
            self.socketio.emit('predicted_viscosity_summary_update', payload)
        except Exception as e:
            print(f"Warning: Failed to emit predicted viscosity summary: {e}")

    def emit_characterization(self, event: Dict):
        """Store and broadcast a characterization engine event."""
        try:
            from viscometry.rheology.live_adapter import SUMMARY_KEY

            if not isinstance(event, dict):
                return
            event_type = str(event.get("type") or "")
            cell_id = event.get("cell_id")
            if cell_id is None:
                return
            cell_key = str(int(cell_id))
            payload = dict(event)

            with self.control_lock:
                if event_type == "reset":
                    self.characterization_results.pop(cell_key, None)
                elif event_type == "rpm_fit":
                    rpm = payload.get("rpm")
                    if rpm is not None:
                        if cell_key not in self.characterization_results:
                            self.characterization_results[cell_key] = {}
                        self.characterization_results[cell_key][str(float(rpm))] = payload
                elif event_type == "summary":
                    if cell_key not in self.characterization_results:
                        self.characterization_results[cell_key] = {}
                    self.characterization_results[cell_key][SUMMARY_KEY] = payload

            socket_event = {
                "point": "characterization_point",
                "z_slice": "characterization_z_slice",
                "rpm_fit": "characterization_rpm_fit",
                "summary": "characterization_summary",
                "reset": "characterization_reset",
            }.get(event_type)
            if socket_event:
                self.socketio.emit(socket_event, payload)

        except Exception as e:
            print(f"Warning: Failed to emit characterization: {e}")

    def emit_recovery_update(self, payload: Dict):
        """Broadcast live post-overrange recovery pause status to web clients."""
        try:
            self.socketio.emit('discovery_recovery_update', payload)
        except Exception as e:
            print(f"Warning: Failed to emit recovery update: {e}")

    def emit_discovery_update(self, payload: Dict):
        """Store and broadcast Discovery Mode probe / convergence status."""
        try:
            cell_id = payload.get("cell_id")
            if cell_id is not None:
                with self.control_lock:
                    self.discovery_results_by_cell[str(int(cell_id))] = dict(payload)
            self.socketio.emit('discovery_update', payload)
        except Exception as e:
            print(f"Warning: Failed to emit discovery update: {e}")

    def record_discovery_result(self, cell_id: int, result: Dict) -> None:
        """Persist discovery outcome for a cell (CSV/review); emits via emit_discovery_update."""
        payload = dict(result) if isinstance(result, dict) else {}
        payload["cell_id"] = int(cell_id)
        self.emit_discovery_update(payload)

    def _load_experiment_history(self):
        """Load shared experiment history from disk if available."""
        try:
            os.makedirs(os.path.dirname(self.experiment_history_path), exist_ok=True)
            if os.path.exists(self.experiment_history_path):
                with open(self.experiment_history_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    loaded = data if isinstance(data, list) else []
            else:
                loaded = []
            deduped = _dedupe_experiment_history_list(loaded)
            self.experiment_history = deduped
            if deduped != loaded:
                self._persist_experiment_history()
        except Exception as e:
            print(f"Warning: Failed to load experiment history: {e}")
            self.experiment_history = []

    def _persist_experiment_history(self):
        """Persist shared experiment history to disk."""
        try:
            os.makedirs(os.path.dirname(self.experiment_history_path), exist_ok=True)
            with open(self.experiment_history_path, 'w', encoding='utf-8') as f:
                json.dump(self.experiment_history, f, ensure_ascii=True, indent=2)
        except Exception as e:
            print(f"Warning: Failed to persist experiment history: {e}")

    def get_experiment_history(self):
        """Return a shallow copy of shared experiment history."""
        with self.control_lock:
            return list(self.experiment_history)

    def add_experiment_history_entry(self, entry: Dict):
        """Add or update an experiment history entry and persist it."""
        if not isinstance(entry, dict):
            return
        exp_id = str(entry.get('id') or '').strip()
        if not exp_id:
            return

        incoming_run_start = _finite_run_start_ts(entry)
        if "cell_termination_reasons" in entry:
            entry = dict(entry)
            entry["cell_termination_reasons"] = _string_key_cell_termination_reasons(
                entry.get("cell_termination_reasons")
            )

        with self.control_lock:
            filtered = []
            for existing in self.experiment_history:
                if str(existing.get('id')) == exp_id:
                    continue
                if (
                    incoming_run_start is not None
                    and _run_start_ts_matches(existing.get('runStartTsSec'), incoming_run_start)
                ):
                    continue
                filtered.append(existing)
            filtered.insert(0, entry)
            self.experiment_history = filtered[:200]
            self._persist_experiment_history()

    def delete_experiment_history_entry(self, experiment_id: str) -> bool:
        """Delete an experiment history entry by id and persist changes."""
        with self.control_lock:
            before = len(self.experiment_history)
            self.experiment_history = [
                e for e in self.experiment_history
                if str(e.get('id')) != str(experiment_id)
            ]
            removed = len(self.experiment_history) != before
            if removed:
                self._persist_experiment_history()
            return removed
        
    def add_measurement_point(
        self,
        height: float,
        rotational_drag: float,
        rpm: float,
        cell_id: int,
        hit_detected: Optional[bool] = None,
        sample_count: int = 1,
        elapsed_time: Optional[float] = None,
    ):
        """Add a new measurement point.

        sample_count: viscometer torque samples represented by this point (e.g. one live
        stream row = 1; a single summary row for an RPM dwell = number of reads in that dwell).
        elapsed_time: seconds since the start of the current RPM dwell (for dwell-time charts).
        """
        try:
            # Sanitize rotational_drag: replace inf with None for JSON serialization
            safe_drag = None if (isinstance(rotational_drag, float) and math.isinf(rotational_drag)) else rotational_drag
            
            # Sanitize torque calculation to handle potential inf
            torque_calc = safe_drag * rpm if safe_drag is not None else None
            
            try:
                sc = int(sample_count)
            except (TypeError, ValueError):
                sc = 1
            if sc < 1:
                sc = 1

            safe_elapsed = None
            if elapsed_time is not None:
                try:
                    safe_elapsed = float(elapsed_time)
                except (TypeError, ValueError):
                    safe_elapsed = None

            measurement = {
                'timestamp': time.time(),
                'height': height,
                'rotational_drag': safe_drag,
                'torque_percent': torque_calc,
                'rpm': rpm,
                'cell_id': cell_id,
                'hit_detected': bool(hit_detected) if hit_detected is not None else None,
                'sample_count': sc,
                'elapsed_time': safe_elapsed,
            }
            self.measurement_data.append(measurement)
            
            # Emit to connected clients
            try:
                self.socketio.emit('new_measurement', measurement)
            except Exception as emit_error:
                print(f"Warning: Failed to emit measurement: {emit_error}")
        except Exception as e:
            print(f"Error in add_measurement_point: {e}")
        
    def record_timing_window(self, cell_id: int, window: Dict[str, Any]) -> None:
        """Append a per-window timing sample for later training (user-save only)."""
        try:
            key = str(int(cell_id))
            if not isinstance(window, dict):
                return
            self.timing_windows_by_cell.setdefault(key, []).append(dict(window))
        except Exception as exc:
            print(f"Warning: record_timing_window failed ({exc})")

    def _eta_status_fields(self) -> Dict[str, Any]:
        return {
            "eta_predicted_total_s": self.eta_predicted_total_s,
            "eta_band_low_s": self.eta_band_low_s,
            "eta_band_high_s": self.eta_band_high_s,
            "eta_phase": self.eta_phase,
        }

    def _clear_eta_prediction(self) -> None:
        # Keep eta_prediction_frozen until the next request_start so commit residuals survive stop.
        self.eta_predicted_total_s = None
        self.eta_band_low_s = None
        self.eta_band_high_s = None
        self.eta_phase = None
        self._eta_n_rpms_override = None
        self._eta_mu_cp_override = None

    def _planned_run_geometry(self) -> Dict[str, Any]:
        runtime = self.get_runtime_settings()
        cells = runtime.get("selected_cells") or []
        try:
            n_cells = max(1, len([int(c) for c in cells]))
        except Exception:
            n_cells = 1
        rpm_map = runtime.get("cell_rpm_map") or {}
        test_rpms = runtime.get("test_rpms") or []
        n_rpms = 1
        try:
            counts = []
            for c in cells:
                key = str(int(c))
                rpms = rpm_map.get(key) or rpm_map.get(int(c)) or test_rpms
                if isinstance(rpms, list) and rpms:
                    counts.append(len(rpms))
            if counts:
                n_rpms = max(1, int(max(counts)))
            elif isinstance(test_rpms, list) and test_rpms:
                n_rpms = max(1, len(test_rpms))
        except Exception:
            n_rpms = 1
        discovery = bool(runtime.get("discovery_mode_enabled"))
        max_screen = int(runtime.get("max_screening_rpms") or n_rpms or 6)
        probe_duration = float(runtime.get("discovery_probe_duration_s") or 60.0)
        phase = self.eta_phase or ("probing" if discovery else "measuring")

        mu_cp = self._eta_mu_cp_override
        if mu_cp is None:
            eta_map = runtime.get("discovery_eta_guess_map") or {}
            try:
                vals = [float(v) for v in eta_map.values() if v is not None]
                if vals:
                    # guesses are typically kCp in the UI; convert if small
                    mu_cp = vals[0] * 1000.0 if vals[0] < 500 else vals[0]
            except Exception:
                mu_cp = None

        if self._eta_n_rpms_override is not None:
            n_rpms = max(1, int(self._eta_n_rpms_override))
        elif discovery and phase == "probing":
            n_rpms = max(1, max_screen)
        elif discovery and phase == "measuring":
            n_rpms = max(1, int(self._eta_n_rpms_override or max_screen))

        # Probing phase: only estimate the ladder (~4 min), not the full Z-sweep yet.
        if discovery and phase == "probing":
            discovery_probe_s = estimate_discovery_probe_phase_s(
                max_screening_rpms=max_screen,
                probe_duration_s=probe_duration,
            )
            # Sweep contribution deferred until accepted RPMs are known.
            return {
                "n_cells": n_cells,
                "n_rpms": 0,
                "mu_cp": mu_cp,
                "measurement_duration_s": float(runtime.get("measurement_duration") or 40.0),
                "sample_interval_s": float(runtime.get("sample_interval") or 5.0),
                "dwell_s": float(runtime.get("dwell_seconds") or 2.0),
                "inter_rpm_pause_s": float(runtime.get("inter_rpm_pause") or 2.0),
                "discovery_probe_s": float(discovery_probe_s),
                "eta_phase": phase,
                "max_screening_rpms": max_screen,
            }

        return {
            "n_cells": n_cells,
            "n_rpms": max(1, int(n_rpms)),
            "mu_cp": mu_cp,
            "measurement_duration_s": float(runtime.get("measurement_duration") or 40.0),
            "sample_interval_s": float(runtime.get("sample_interval") or 5.0),
            "dwell_s": float(runtime.get("dwell_seconds") or 2.0),
            "inter_rpm_pause_s": float(runtime.get("inter_rpm_pause") or 2.0),
            "discovery_probe_s": 0.0,
            "eta_phase": phase,
            "max_screening_rpms": max_screen,
        }

    def _refresh_eta_prediction(self, *, freeze: bool) -> None:
        """Compute / refresh total-run ETA from settings and completed progress."""
        try:
            geom = self._planned_run_geometry()
            n_cells = int(geom["n_cells"])
            done = len(self.completed_cells or [])
            remaining = max(0, n_cells - done)
            elapsed_completed = 0.0
            phase = geom.get("eta_phase") or self.eta_phase
            # During/after probing on the active cell, wall clock already includes ladder time.
            if self.experiment_start_ts is not None and (
                done > 0 or phase == "measuring"
            ):
                elapsed_completed = max(0.0, time.time() - float(self.experiment_start_ts))
            posterior = load_posterior()
            n_rpms = int(geom.get("n_rpms") or 0)
            if phase == "probing" and n_rpms <= 0:
                # Probe-only estimate: ladder time + light bookend, no Z-sweep yet.
                probe_s = float(geom.get("discovery_probe_s") or 0.0)
                bookend = float((posterior.get("bookend_s") or {}).get("mean") or 45.0)
                expected = probe_s + bookend
                self.eta_predicted_total_s = expected
                self.eta_band_low_s = max(60.0, expected * 0.7)
                self.eta_band_high_s = expected * 1.35
            else:
                pred = predict_run_seconds(
                    n_cells=n_cells,
                    n_rpms=max(1, n_rpms),
                    mu_cp=geom.get("mu_cp"),
                    measurement_duration_s=float(geom["measurement_duration_s"]),
                    sample_interval_s=float(geom["sample_interval_s"]),
                    dwell_s=float(geom["dwell_s"]),
                    inter_rpm_pause_s=float(geom["inter_rpm_pause_s"]),
                    discovery_probe_s=float(geom.get("discovery_probe_s") or 0.0),
                    remaining_cells=remaining if not freeze else n_cells,
                    elapsed_completed_s=elapsed_completed if not freeze else 0.0,
                    posterior=posterior,
                )
                # When freezing measuring-phase after discovery, include elapsed probe time.
                if freeze and phase == "measuring" and elapsed_completed > 0:
                    # predict_run_seconds with freeze uses elapsed=0; add wall time spent probing.
                    pred = predict_run_seconds(
                        n_cells=n_cells,
                        n_rpms=max(1, n_rpms),
                        mu_cp=geom.get("mu_cp"),
                        measurement_duration_s=float(geom["measurement_duration_s"]),
                        sample_interval_s=float(geom["sample_interval_s"]),
                        dwell_s=float(geom["dwell_s"]),
                        inter_rpm_pause_s=float(geom["inter_rpm_pause_s"]),
                        discovery_probe_s=0.0,
                        remaining_cells=remaining,
                        elapsed_completed_s=elapsed_completed,
                        posterior=posterior,
                    )
                self.eta_predicted_total_s = float(pred.get("expected_s") or 0.0)
                self.eta_band_low_s = float(pred.get("low_s") or self.eta_predicted_total_s)
                self.eta_band_high_s = float(pred.get("high_s") or self.eta_predicted_total_s)
            if freeze:
                self.eta_prediction_frozen = {
                    "expected_s": self.eta_predicted_total_s,
                    "low_s": self.eta_band_low_s,
                    "high_s": self.eta_band_high_s,
                    "geometry": geom,
                    "eta_phase": phase,
                    "frozen_at": time.time(),
                }
        except Exception as exc:
            print(f"Warning: _refresh_eta_prediction failed ({exc})")

    def refresh_eta_after_discovery(
        self,
        *,
        discovered_rpms: Optional[List[float]] = None,
        eta_estimate_cp: Optional[float] = None,
    ) -> None:
        """
        Rebuild ETA after the torque ladder accepts speeds.

        total ≈ elapsed_so_far + remaining Z-sweep for accepted RPMs (+ later cells).
        """
        try:
            rpms = [float(r) for r in (discovered_rpms or []) if r is not None]
            self._eta_n_rpms_override = max(1, len(rpms)) if rpms else None
            if eta_estimate_cp is not None:
                try:
                    v = float(eta_estimate_cp)
                    # Discovery eta_estimate is typically cP already; accept kCp if tiny.
                    self._eta_mu_cp_override = v * 1000.0 if 0 < v < 500 else v
                except (TypeError, ValueError):
                    self._eta_mu_cp_override = None
            self.eta_phase = "measuring"
            self._refresh_eta_prediction(freeze=True)
            self.socketio.emit(
                "eta_update",
                {
                    **self._eta_status_fields(),
                    "experiment_start_ts": self.experiment_start_ts,
                },
            )
            print(
                f"ETA refreshed after discovery: "
                f"{self.eta_predicted_total_s:.0f}s "
                f"(n_rpms={self._eta_n_rpms_override}, phase=measuring)"
            )
        except Exception as exc:
            print(f"Warning: refresh_eta_after_discovery failed ({exc})")

    def _append_timing_training_from_commit(
        self,
        experiment_entry: Dict[str, Any],
        run_context: Optional[Dict[str, Any]],
    ) -> None:
        """Append-only training rows after a user save. Never called on history delete."""
        frozen_s = None
        try:
            if isinstance(run_context, dict):
                frozen = run_context.get("eta_prediction_frozen") or self.eta_prediction_frozen
            else:
                frozen = self.eta_prediction_frozen
            if isinstance(frozen, dict) and frozen.get("expected_s") is not None:
                frozen_s = float(frozen["expected_s"])
        except Exception:
            frozen_s = None
        rows = rows_from_commit(
            experiment_entry,
            run_context=run_context,
            frozen_prediction_s=frozen_s,
        )
        if not rows:
            return
        written = append_rows(rows)
        if written:
            print(f"Timing training: appended {written} row(s)")
            try:
                update_posterior_from_rows(rows)
            except Exception as exc:
                print(f"Warning: timing posterior update failed ({exc})")

    def set_running_state(self, is_running: bool):
        """Set running state"""
        previous_state = self.is_running
        self.is_running = is_running
        if is_running:
            try:
                if getattr(self, 'lid_tool', None) is not None:
                    self.lid_tool.request_stop()
            except Exception:
                pass
            try:
                if getattr(self, 'wash_trial', None) is not None:
                    self.wash_trial.request_stop()
            except Exception:
                pass
            try:
                self.stop_all_testing_devices()
            except Exception:
                pass
            self._disconnect_testing_session()
        if not is_running:
            self.experiment_start_ts = None
            self.current_cell_start_ts = None
            self._clear_eta_prediction()
            self.lid_phase = None
            self.lid_phase_cell = None
            if previous_state:
                self.socketio.emit('experiment_stop', {})
                self.broadcast_lid_update()
        if previous_state != is_running:
            runtime = self.get_runtime_settings()
            discovery_enabled = bool((runtime or {}).get('discovery_mode_enabled', False))
            discovery_mode_active = bool(is_running and discovery_enabled)
            self.socketio.emit('running_state_update', {
                'is_running': is_running,
                'discovery_mode_active': discovery_mode_active,
                **self._eta_status_fields(),
            })
            if is_running and discovery_enabled:
                self.broadcast_discovery_mode()
        # If a calibration run just stopped, clear calibration_mode and refresh status
        if not is_running and self.calibration_mode:
            self.calibration_mode = False
            try:
                self._refresh_calibration_summary()
                self.socketio.emit('calibration_status_update', self._calibration_summary)
            except Exception:
                pass

    def set_pump_controller(self, pump_controller):
        """Register active PumpESP32 controller used by testing endpoints."""
        self.pump_controller = pump_controller
        self.testing_session_connected = bool(pump_controller)

    def configure_pump_connection(self, port: Optional[str] = None, baud: Optional[int] = None, virtual: Optional[bool] = None):
        """Configure pump connection parameters used by idle testing sessions."""
        if port:
            self.testing_pump_port = str(port)
        if baud is not None:
            self.testing_pump_baud = int(baud)
        if virtual is not None:
            self.testing_pump_virtual = bool(virtual)

    def get_viscometer_health(self) -> Dict[str, Any]:
        with self._viscometer_health_lock:
            return dict(self.viscometer_health)

    def check_viscometer_health(self) -> Dict[str, Any]:
        """Probe the viscometer COM link via a short-lived 32-bit worker session."""
        if self.is_running:
            result = {
                'ok': False,
                'state': 'busy',
                'message': 'Viscometer check unavailable during an active run',
                'error': 'A viscometry run owns the instrument serial port.',
            }
            with self._viscometer_health_lock:
                self.viscometer_health.update(result)
                self.viscometer_health['checked_at'] = time.time()
            return {**self.get_viscometer_health(), 'testing_status': self.get_testing_status()}

        lid = getattr(self, 'lid_tool', None)
        wash = getattr(self, 'wash_trial', None)
        if (lid is not None and getattr(lid, 'busy', False)) or (
            wash is not None and getattr(wash, 'busy', False)
        ):
            result = {
                'ok': False,
                'state': 'busy',
                'message': 'Viscometer check unavailable while Testing motion is active',
                'error': 'Wait for lid tool or wash trial to finish.',
            }
            with self._viscometer_health_lock:
                self.viscometer_health.update(result)
                self.viscometer_health['checked_at'] = time.time()
            return {**self.get_viscometer_health(), 'testing_status': self.get_testing_status()}

        with self.testing_control_lock:
            if self.testing_request_in_progress:
                result = {
                    'ok': False,
                    'state': 'busy',
                    'message': 'Another testing action is in progress',
                }
                with self._viscometer_health_lock:
                    self.viscometer_health.update(result)
                    self.viscometer_health['checked_at'] = time.time()
                return {**self.get_viscometer_health(), 'testing_status': self.get_testing_status()}
            self.testing_request_in_progress = True

        with self._viscometer_health_lock:
            self.viscometer_health.update({
                'state': 'checking',
                'ok': None,
                'message': 'Checking viscometer connection…',
                'error': None,
            })

        self.update_status('Testing: checking viscometer connection')
        try:
            from viscometry.hardware.viscometer.health import probe_viscometer

            probe = probe_viscometer(reidentify=True)
            checked_at = time.time()
            with self._viscometer_health_lock:
                self.viscometer_health = {
                    'state': str(probe.get('state') or ('ok' if probe.get('ok') else 'error')),
                    'ok': bool(probe.get('ok')),
                    'message': str(
                        probe.get('message')
                        or ('Connected' if probe.get('ok') else 'Viscometer check failed')
                    ),
                    'error': probe.get('error'),
                    'port': probe.get('port'),
                    'baud': probe.get('baud'),
                    'elapsed_s': probe.get('elapsed_s'),
                    'identify': probe.get('identify') or probe.get('identify_raw'),
                    'proto': probe.get('proto'),
                    'checked_at': checked_at,
                }
            if probe.get('ok'):
                self.update_status(
                    f"Testing: viscometer OK ({probe.get('port')} @ {probe.get('baud')})"
                )
            else:
                err = probe.get('error') or probe.get('message') or 'check failed'
                self.update_status(f"Testing: viscometer check failed — {err}")
            return {**self.get_viscometer_health(), 'testing_status': self.get_testing_status()}
        finally:
            with self.testing_control_lock:
                self.testing_request_in_progress = False

    def _testing_device_command_map(self) -> Dict[str, Dict[str, bytes]]:
        return {
            'washing_rotor': {'start': b"M1", 'stop': b"SM1"},
            'drying_rotor': {'start': b"M2", 'stop': b"SM2"},
            'filling_pump': {'start': b"P1", 'stop': b"SP1"},
            'draining_pump': {'start': b"R1", 'stop': b"SR1"},
        }

    def get_testing_status(self) -> Dict:
        with self.testing_control_lock:
            states = dict(self.testing_device_states)
            busy = bool(self.testing_request_in_progress)
        wash_busy = bool(getattr(self.wash_trial, 'busy', False)) if getattr(self, 'wash_trial', None) else False
        return {
            'enabled': not self.is_running,
            'is_running': self.is_running,
            'busy': busy or wash_busy,
            'connected': bool(self.testing_session_connected and self.pump_controller),
            'last_error': self.testing_session_last_error,
            'devices': states,
            'wash_trial': self.wash_trial.status() if getattr(self, 'wash_trial', None) else None,
            'viscometer': self.get_viscometer_health(),
        }

    def _set_testing_device_state(self, device: str, state: str):
        with self.testing_control_lock:
            if device in self.testing_device_states:
                self.testing_device_states[device] = state

    def _set_all_testing_device_states(self, state: str = 'idle'):
        with self.testing_control_lock:
            for key in self.testing_device_states:
                self.testing_device_states[key] = state

    def _send_testing_command(self, pump, command: bytes) -> bool:
        if not pump:
            return False
        if hasattr(pump, 'send_command_with_ack'):
            return bool(
                pump.send_command_with_ack(
                    command,
                    timeout=3.0,
                    max_retries=2,
                    should_abort=lambda: self.should_stop() or self.is_running,
                )
            )
        if hasattr(pump, 'send_tag'):
            pump.send_tag(command)
            return True
        return False

    def _create_testing_session_pump(self):
        # Local import avoids run-loop module coupling at import time.
        from viscometry.hardware.pump import PumpESP32

        pump = PumpESP32(
            port=self.testing_pump_port,
            baud=self.testing_pump_baud,
            virtual=self.testing_pump_virtual,
        )
        pump.open()
        ready = self._send_testing_command(pump, b"ST")
        if not ready:
            try:
                pump.close()
            except Exception:
                pass
            return None
        return pump

    def _disconnect_testing_session(self):
        pump = self.pump_controller
        self.pump_controller = None
        self.testing_session_connected = False
        if pump:
            try:
                pump.close()
            except Exception:
                pass

    def _ensure_testing_session_connected(self):
        if self.pump_controller and self.testing_session_connected:
            return True

        pump = self._create_testing_session_pump()
        if not pump:
            self.testing_session_connected = False
            self.testing_session_last_error = "Unable to initialize pump controller for testing"
            self.pump_controller = None
            return False

        self.pump_controller = pump
        self.testing_session_connected = True
        self.testing_session_last_error = None
        return True

    def _handle_testing_action(self, device: str, action: str):
        mapping = self._testing_device_command_map()
        if device not in mapping:
            return jsonify({'ok': False, 'error': f"Unknown device '{device}'"}), 400
        if action not in ('start', 'stop'):
            return jsonify({'ok': False, 'error': f"Unknown action '{action}'"}), 400
        if self.is_running:
            return jsonify({'ok': False, 'error': 'Testing is unavailable during an active viscometry run'}), 409
        if getattr(self, 'wash_trial', None) is not None and self.wash_trial.busy:
            return jsonify({
                'ok': False,
                'error': 'Wash trial is running — wait until it finishes.',
                'testing_status': self.get_testing_status(),
            }), 409
        with self.testing_control_lock:
            self.testing_request_in_progress = True
            self.testing_device_states[device] = 'pending'

        try:
            if not self._ensure_testing_session_connected():
                self._set_testing_device_state(device, 'error')
                return jsonify({
                    'ok': False,
                    'device': device,
                    'action': action,
                    'state': 'error',
                    'error': 'Unable to initialize pump controller for testing',
                    'testing_status': self.get_testing_status(),
                }), 503

            success = self._send_testing_command(self.pump_controller, mapping[device][action])
            state = 'running' if (success and action == 'start') else 'idle'
            if not success:
                state = 'error'
                self.testing_session_last_error = "Failed to send command to pump controller"
                self._disconnect_testing_session()
            self._set_testing_device_state(device, state)
            if state != 'error':
                self.update_status(f"Testing: {action} {device.replace('_', ' ')}")

            response = {
                'ok': success,
                'device': device,
                'action': action,
                'state': state,
                'testing_status': self.get_testing_status(),
            }
            if success:
                return jsonify(response)
            return jsonify({**response, 'error': 'Failed to send command to pump controller'}), 502
        finally:
            with self.testing_control_lock:
                self.testing_request_in_progress = False

    def stop_all_testing_devices(self) -> Dict:
        mapping = self._testing_device_command_map()
        try:
            if getattr(self, 'wash_trial', None) is not None and self.wash_trial.busy:
                self.wash_trial.request_stop()
        except Exception:
            pass
        with self.testing_control_lock:
            self.testing_request_in_progress = True
        try:
            if not self._ensure_testing_session_connected():
                self._set_all_testing_device_states('idle')
                return {
                    'ok': False,
                    'error': 'Unable to initialize pump controller for testing',
                    'testing_status': self.get_testing_status(),
                }

            failures = []
            for device, commands in mapping.items():
                self._set_testing_device_state(device, 'pending')
                if self._send_testing_command(self.pump_controller, commands['stop']):
                    self._set_testing_device_state(device, 'idle')
                else:
                    self._set_testing_device_state(device, 'error')
                    failures.append(device)
            if not failures:
                self.update_status("Testing: all devices stopped")
                self.testing_session_last_error = None
            else:
                self.testing_session_last_error = "One or more testing devices failed to stop"
            return {
                'ok': not failures,
                'stopped': [d for d in mapping if d not in failures],
                'failed': failures,
                'testing_status': self.get_testing_status(),
            }
        finally:
            with self.testing_control_lock:
                self.testing_request_in_progress = False
        
    def start_server(self, debug=False):
        """Start the web server"""
        print(f"Starting Viscometry Web Interface on http://localhost:{self.port}")
        self.socketio.run(self.app, host='0.0.0.0', port=self.port, debug=debug, allow_unsafe_werkzeug=True)
        
    def start_in_thread(self, debug=False):
        """Start web server in background thread"""
        thread = threading.Thread(target=self.start_server, args=(debug,), daemon=True)
        thread.start()
        return thread

# Global instance for easy access
web_interface = ViscometryWebInterface(port=5002)
