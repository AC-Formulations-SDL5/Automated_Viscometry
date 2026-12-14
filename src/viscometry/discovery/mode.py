"""
Discovery Mode — pure RPM selection logic (no hardware dependencies).

Finds spindle RPM that yields 25–35% torque at bulk-offset Z (rough hit-point + offset).
Uses continuous power-law RPM ↔ viscosity calibration.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from viscometry.calibration.store import load_calibration
from viscometry.discovery.rpm_calibration import (
    A_CAL,
    B_CAL,
    DEFAULT_RPM_MAX,
    DEFAULT_RPM_MIN,
    TARGET_TORQUE_REF,
    clamp_hardware_rpm,
    eta_from_rpm_torque,
    initial_rpm_for_discovery,
    round_rpm_2dp,
    suggest_next_rpm_continuous,
)
from viscometry.discovery.torque_ladder import (
    LADDER_TARGETS,
    fit_n_probe,
    is_newtonian_probe,
    is_thin_sample_torque,
    MIN_RPM_SPAN_FOR_N,
    MIN_STEP_N,
    WINDOW_FIT_METHODS,
    ladder_window_for_n,
    rpm_step_policy,
    select_screening_rpms,
    select_thin_sample_rpms,
    solve_rpm_for_torque,
    suggest_rpm_for_torque_target,
    t_top_target,
    thin_sample_rpm_grid,
    torque_in_target_window,
    torque_window_for_target,
)
from viscometry.discovery.types import (
    DiscoveryConfig,
    DiscoveryProbeRecord,
    DiscoveryResult,
    ProbeExecutor,
)

from viscometry.paths import calibration_file

_CONFIG_PATH = calibration_file("discovery_bulk_calibration.json")

# Module-level defaults (overridden by DiscoveryConfig / JSON)
K_BULK: float = 6.047104982213263e-04
TARGET_TORQUE_BULK: float = 30.0
TORQUE_WINDOW_BULK: Tuple[float, float] = (25.0, 35.0)
HIT_POINT_OFFSET_MM: float = 0.4
VALID_RPM_LIST: Tuple[float, ...] = (
    0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 1.0, 1.2, 1.3, 1.4, 1.7, 1.8,
    2.1, 2.2, 2.3, 2.6, 2.7, 3.5, 4.0, 4.2, 5.0, 5.5, 5.6, 5.8, 6.0, 8.0,
    8.3, 8.6, 9.0, 10.0, 15.0, 16.0, 34.0, 43.0, 47.0, 48.0, 90.0, 120.0, 200.0,
)
MAX_ITERATIONS: int = 3
DEFAULT_LADDER_TARGETS: Tuple[float, ...] = LADDER_TARGETS
DEFAULT_LADDER_TOLERANCE_PCT: float = 2.5
DEFAULT_NEWTONIAN_N_THRESHOLD: float = 0.975
DEFAULT_SQUEEZE_BOUNDARY_BASE: float = 0.6
DEFAULT_LADDER_MAX_ITER_PER_TARGET: int = 8
DEFAULT_LANDING_TORQUE_WINDOW: Tuple[float, float] = (45.0, 55.0)
DEFAULT_MIN_LADDER_POINTS: int = 3
DEFAULT_MIN_POWER_LAW_R2: float = 0.85
DEFAULT_THIN_SAMPLE_ENABLED: bool = True
DEFAULT_TORQUE_FLOOR_PCT: float = 1.0
DEFAULT_THIN_SAMPLE_RPM_STEP: float = 10.0


def _parse_float_tuple(raw: object, default: Tuple[float, ...]) -> Tuple[float, ...]:
    if isinstance(raw, (list, tuple)) and raw:
        return tuple(float(v) for v in raw)
    return default


def load_discovery_config(*, config_path: Optional[str] = None) -> DiscoveryConfig:
    """Load DiscoveryConfig from JSON; fall back to module constants if missing."""
    path = Path(config_path) if config_path else _CONFIG_PATH
    data: dict = {}
    if path.exists():
        try:
            with path.open("r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                data = raw
        except Exception:
            pass

    tw = data.get("torque_window_bulk", list(TORQUE_WINDOW_BULK))
    if isinstance(tw, (list, tuple)) and len(tw) >= 2:
        torque_window = (float(tw[0]), float(tw[1]))
    else:
        torque_window = TORQUE_WINDOW_BULK

    valid = data.get("valid_rpms", list(VALID_RPM_LIST))
    if isinstance(valid, list) and valid:
        valid_rpms = tuple(float(v) for v in valid)
    else:
        valid_rpms = VALID_RPM_LIST

    lw = data.get("landing_torque_window", list(DEFAULT_LANDING_TORQUE_WINDOW))
    if isinstance(lw, (list, tuple)) and len(lw) >= 2:
        landing_window = (float(lw[0]), float(lw[1]))
    else:
        landing_window = DEFAULT_LANDING_TORQUE_WINDOW

    return DiscoveryConfig(
        k_bulk=float(data.get("k_bulk", K_BULK)),
        target_torque=float(data.get("target_torque_bulk", TARGET_TORQUE_BULK)),
        torque_window=torque_window,
        hit_point_offset_mm=float(data.get("hit_point_offset_mm", HIT_POINT_OFFSET_MM)),
        valid_rpms=valid_rpms,
        max_iterations=int(data.get("max_iterations", MAX_ITERATIONS)),
        a_cal=float(data.get("a_cal", A_CAL)),
        b_cal=float(data.get("b_cal", B_CAL)),
        rpm_min=float(data.get("rpm_min", DEFAULT_RPM_MIN)),
        rpm_max=float(data.get("rpm_max", DEFAULT_RPM_MAX)),
        cold_start_rpm=float(data.get("cold_start_rpm", 5.0)),
        surface_torque_ref=float(data.get("surface_torque_ref", TARGET_TORQUE_REF)),
        a_cal_r_squared=float(data.get("a_cal_r_squared", 0.0)),
        rpm_selection_mode=str(data.get("rpm_selection_mode", "continuous")),
        discovery_stage2_enabled=bool(data.get("discovery_stage2_enabled", True)),
        ladder_targets=_parse_float_tuple(
            data.get("ladder_targets"), DEFAULT_LADDER_TARGETS
        ),
        ladder_tolerance_pct=float(
            data.get("ladder_tolerance_pct", DEFAULT_LADDER_TOLERANCE_PCT)
        ),
        newtonian_n_threshold=float(
            data.get("newtonian_n_threshold", DEFAULT_NEWTONIAN_N_THRESHOLD)
        ),
        squeeze_boundary_base=float(
            data.get("squeeze_boundary_base", DEFAULT_SQUEEZE_BOUNDARY_BASE)
        ),
        hello_probe_rpm=float(data.get("hello_probe_rpm", 5.0)),
        ladder_max_iterations_per_target=int(
            data.get("ladder_max_iterations_per_target", DEFAULT_LADDER_MAX_ITER_PER_TARGET)
        ),
        landing_torque_window=landing_window,
        min_ladder_points_for_fit=int(
            data.get("min_ladder_points_for_fit", DEFAULT_MIN_LADDER_POINTS)
        ),
        min_power_law_r_squared=float(
            data.get("min_power_law_r_squared", DEFAULT_MIN_POWER_LAW_R2)
        ),
        thin_sample_enabled=bool(
            data.get("thin_sample_enabled", DEFAULT_THIN_SAMPLE_ENABLED)
        ),
        torque_floor_pct=float(
            data.get("torque_floor_pct", DEFAULT_TORQUE_FLOOR_PCT)
        ),
        thin_sample_rpm_step=float(
            data.get("thin_sample_rpm_step", DEFAULT_THIN_SAMPLE_RPM_STEP)
        ),
    )


def default_discovery_config() -> DiscoveryConfig:
    return load_discovery_config()


def get_bulk_probe_z(
    cell_id: int,
    *,
    offset_mm: float = HIT_POINT_OFFSET_MM,
    default_safe_z: Optional[float] = None,
) -> Optional[float]:
    """rough_hit_point(cell_id) + offset_mm; None if cell not calibrated."""
    try:
        cal = load_calibration()
        cells = cal.get("cells", {}) if isinstance(cal, dict) else {}
        key = str(int(cell_id))
        if key not in cells:
            return None
        rough_z = float(cells[key])
        return rough_z + float(offset_mm)
    except Exception:
        return None


def check_range_limits(
    torque_pct: float,
    rpm: float,
    *,
    rpm_min: float,
    rpm_max: float,
    over_range_torque_pct: float = 85.0,
    under_range_torque_pct: float = 5.0,
) -> Optional[str]:
    if rpm <= rpm_min + 1e-9 and torque_pct >= over_range_torque_pct:
        return "over_range"
    if rpm >= rpm_max - 1e-9 and torque_pct <= under_range_torque_pct:
        return "under_range"
    return None


def _torque_in_window(torque: float, window: Tuple[float, float]) -> bool:
    return window[0] <= torque <= window[1]


def discover_rpm(
    cell_id: int,
    probe: ProbeExecutor,
    *,
    eta_guess: Optional[float] = None,
    material_label: Optional[str] = None,
    config: Optional[DiscoveryConfig] = None,
    max_iterations: Optional[int] = None,
    on_probe: Optional[Callable[[DiscoveryProbeRecord, "DiscoveryResult"], None]] = None,
) -> DiscoveryResult:
    """Iterative bulk-offset RPM discovery using continuous power-law calibration."""
    cfg = config or default_discovery_config()
    max_iter = max_iterations if max_iterations is not None else cfg.max_iterations
    t_min, t_max = cfg.torque_window

    target_z = get_bulk_probe_z(cell_id, offset_mm=cfg.hit_point_offset_mm)
    empty: DiscoveryResult = {
        "rpm": None,
        "eta_estimate": None,
        "status": "uncalibrated_cell",
        "iterations": 0,
        "probes": [],
        "target_z_mm": target_z,
        "material_label": material_label,
        "from_cache": False,
    }
    if target_z is None:
        return empty

    rpm = round_rpm_2dp(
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

    probes: List[DiscoveryProbeRecord] = []
    status: str = "max_iter_reached"
    final_rpm: Optional[float] = None
    final_eta: Optional[float] = None

    for iteration in range(1, max_iter + 1):
        torque = probe(cell_id, target_z, rpm)
        if torque is None:
            return {
                "rpm": None,
                "eta_estimate": None,
                "status": "probe_failed",
                "iterations": iteration,
                "probes": probes,
                "target_z_mm": target_z,
                "material_label": material_label,
                "from_cache": False,
            }

        eta_est = eta_from_rpm_torque(
            rpm,
            torque,
            a_cal=cfg.a_cal,
            b_cal=cfg.b_cal,
            reference_torque=cfg.surface_torque_ref,
        )
        rpm_recorded = round_rpm_2dp(rpm)
        probes.append(
            DiscoveryProbeRecord(
                rpm=rpm_recorded,
                torque=float(torque),
                eta_est=None if eta_est != eta_est else float(eta_est),
                z_mm=float(target_z),
            )
        )

        if on_probe is not None:
            partial: DiscoveryResult = {
                "rpm": rpm_recorded,
                "eta_estimate": None if eta_est != eta_est else float(eta_est),
                "status": "probing",
                "iterations": len(probes),
                "probes": list(probes),
                "target_z_mm": target_z,
                "material_label": material_label,
                "from_cache": False,
            }
            try:
                on_probe(probes[-1], partial)
            except Exception:
                pass

        range_status = check_range_limits(
            torque,
            rpm,
            rpm_min=cfg.rpm_min,
            rpm_max=cfg.rpm_max,
            over_range_torque_pct=cfg.over_range_torque_pct,
            under_range_torque_pct=cfg.under_range_torque_pct,
        )
        if range_status:
            return {
                "rpm": None,
                "eta_estimate": None,
                "status": range_status,
                "iterations": iteration,
                "probes": probes,
                "target_z_mm": target_z,
                "material_label": material_label,
                "from_cache": False,
            }

        if _torque_in_window(torque, cfg.torque_window):
            status = "converged"
            final_rpm = rpm_recorded
            final_eta = None if eta_est != eta_est else float(eta_est)
            break

        rpm_next = round_rpm_2dp(
            suggest_next_rpm_continuous(
                rpm,
                torque,
                target_torque=cfg.target_torque,
                rpm_min=cfg.rpm_min,
                rpm_max=cfg.rpm_max,
            )
        )

        if rpm > 0 and abs(rpm_next - rpm) / rpm < cfg.rpm_stability_rel_tol:
            status = "converged_by_stability"
            final_rpm = rpm_next
            final_eta = None if eta_est != eta_est else float(eta_est)
            break

        rpm = rpm_next
    else:
        if probes:
            last = probes[-1]
            final_rpm = last["rpm"]
            final_eta = last.get("eta_est")

    return {
        "rpm": final_rpm,
        "eta_estimate": final_eta,
        "status": status,
        "iterations": len(probes),
        "probes": probes,
        "target_z_mm": target_z,
        "material_label": material_label,
        "from_cache": False,
    }


def is_discovery_success(result: DiscoveryResult) -> bool:
    return result.get("status") in ("converged", "converged_by_stability")


def _empty_stage2_result(
    cell_id: int,
    target_z: Optional[float],
    material_label: Optional[str],
    status: str,
) -> DiscoveryResult:
    return DiscoveryResult(
        rpm=None,
        eta_estimate=None,
        status=status,
        iterations=0,
        probes=[],
        target_z_mm=target_z,
        material_label=material_label,
        from_cache=False,
        ladder_status="failed",
    )


def _append_probe_record(
    probes: List[DiscoveryProbeRecord],
    *,
    rpm: float,
    torque: float,
    z_mm: float,
    cfg: DiscoveryConfig,
    ladder_target_pct: Optional[float] = None,
) -> DiscoveryProbeRecord:
    eta_est = eta_from_rpm_torque(
        rpm,
        torque,
        a_cal=cfg.a_cal,
        b_cal=cfg.b_cal,
        reference_torque=cfg.surface_torque_ref,
    )
    record = DiscoveryProbeRecord(
        rpm=round_rpm_2dp(rpm),
        torque=float(torque),
        eta_est=None if eta_est != eta_est else float(eta_est),
        z_mm=float(z_mm),
        ladder_target_pct=ladder_target_pct,
    )
    probes.append(record)
    return record


def _emit_partial(
    on_probe: Optional[Callable[[DiscoveryProbeRecord, DiscoveryResult], None]],
    record: DiscoveryProbeRecord,
    partial: DiscoveryResult,
) -> None:
    if on_probe is None:
        return
    try:
        on_probe(record, partial)
    except Exception:
        pass


def _build_partial_result(
    probes: List[DiscoveryProbeRecord],
    *,
    target_z: float,
    material_label: Optional[str],
    status: str = "ladder_probing",
    extra: Optional[dict] = None,
) -> DiscoveryResult:
    partial: DiscoveryResult = DiscoveryResult(
        rpm=probes[-1]["rpm"] if probes else None,
        eta_estimate=probes[-1].get("eta_est") if probes else None,
        status=status,
        iterations=len(probes),
        probes=list(probes),
        target_z_mm=target_z,
        material_label=material_label,
        from_cache=False,
    )
    if extra:
        for key, val in extra.items():
            partial[key] = val  # type: ignore[literal-required]
    return partial


_SCREENING_LO = 20.0
_SCREENING_HI = 45.0


def _near_rpm(rpm: float, limit: float) -> bool:
    return abs(float(rpm) - float(limit)) <= 0.02


def _rpm_collision(a: float, b: float) -> bool:
    """True when two speeds round to the same hardware RPM (2 d.p.)."""
    return abs(round_rpm_2dp(a) - round_rpm_2dp(b)) < 1e-9


def assign_ladder_reading(
    converged: Dict[float, Tuple[float, float]],
    targets: Sequence[float],
    rpm: float,
    torque: float,
    *,
    tolerance_pct: float,
) -> Optional[float]:
    """Claim or improve a ladder target for this reading.

    - Prefers the in-window target closest to the measured torque
    - Allows replacing a prior claim when the new torque is closer to target
    - Enforces one RPM → one target (a new reading at that RPM frees the old owner)
    - Remeasuring the same RPM updates which target it belongs to

    Returns the target that was assigned/updated, or None.
    """
    in_window = [
        float(t)
        for t in targets
        if torque_in_target_window(torque, float(t), tolerance_pct=tolerance_pct)
    ]
    if not in_window:
        return None
    in_window.sort(key=lambda t: (abs(float(torque) - t), t))
    rpm_r = round_rpm_2dp(rpm)
    torque_f = float(torque)

    # Newest observation at this RPM wins ownership of the speed.
    for other_t, (other_rpm, _other_torque) in list(converged.items()):
        if _rpm_collision(other_rpm, rpm_r):
            del converged[other_t]

    for target in in_window:
        if target not in converged:
            converged[target] = (rpm_r, torque_f)
            return target

        old_rpm, old_torque = converged[target]
        err_new = abs(torque_f - float(target))
        err_old = abs(float(old_torque) - float(target))
        if _rpm_collision(old_rpm, rpm_r) or err_new + 1e-9 < err_old:
            converged[target] = (rpm_r, torque_f)
            return target
    return None


def _hardware_edge_rung(rpm: float, torque: float) -> dict:
    return {
        "target_pct": float(torque),
        "rpm": float(rpm),
        "torque": float(torque),
        "status": "on_target",
    }


def _edge_covered_by_converged_target(
    torque: float,
    converged: Dict[float, Tuple[float, float]],
    *,
    tolerance_pct: float,
) -> bool:
    """True when an edge reading already sits in a claimed ladder target window.

    Hardware-ceiling probes often land near an existing target (e.g. 40.3% after
    40% already converged). Those edges still help span screening RPMs, but must
    not appear as a second "40%" ladder row.
    """
    try:
        torque_f = float(torque)
    except (TypeError, ValueError):
        return False
    return any(
        torque_in_target_window(torque_f, float(target), tolerance_pct=tolerance_pct)
        for target in converged
    )


def _ladder_fields_from_converged(
    converged: Dict[float, Tuple[float, float]],
    targets: Optional[Tuple[float, ...]] = None,
    *,
    tolerance_pct: float = 2.5,
    max_screening_rpms: int = 6,
    extra_rungs: Optional[list] = None,
    screening_phase: str = "probing",
    ladder_failure_reason: Optional[str] = None,
    unreachable_targets: Optional[Dict[float, str]] = None,
) -> dict:
    ladder = tuple(float(t) for t in (targets if targets is not None else LADDER_TARGETS))
    fields: dict = {}
    for target in ladder:
        key = int(target)
        if float(target) in converged:
            rpm_val, torque_val = converged[float(target)]
            fields[f"rpm_{key}"] = float(rpm_val)
            fields[f"torque_{key}"] = float(torque_val)
    rungs = _screening_rungs(
        ladder,
        converged,
        tolerance_pct=tolerance_pct,
        unreachable_targets=unreachable_targets,
    )
    extras = [row for row in (extra_rungs or []) if isinstance(row, dict)]
    # Keep edges for RPM selection (max-RPM span), but hide ones that duplicate a
    # claimed target torque band in the ladder table.
    display_extras = [
        row
        for row in extras
        if not _edge_covered_by_converged_target(
            row.get("torque"),  # type: ignore[arg-type]
            converged,
            tolerance_pct=tolerance_pct,
        )
    ]
    selection_rungs = list(rungs) + extras
    fields["screening_rungs"] = list(rungs) + display_extras
    fields["ladder_targets"] = [float(t) for t in ladder]
    fields["screening_rpms"] = select_screening_rpms(
        selection_rungs,
        max_rpms=max_screening_rpms,
        torque_lo=float(ladder[0]),
        torque_hi=float(ladder[-1]),
    )
    fields["screening_phase"] = screening_phase
    if ladder_failure_reason:
        fields["ladder_failure_reason"] = ladder_failure_reason
        fields["screening_rpms"] = []
    return fields


def _screening_rungs(
    targets: Tuple[float, ...],
    converged: Dict[float, Tuple[float, float]],
    *,
    tolerance_pct: float,
    unreachable_targets: Optional[Dict[float, str]] = None,
) -> list:
    rows = []
    unreachable = unreachable_targets or {}
    for target in targets:
        t = float(target)
        if t in converged:
            rpm_val, torque_val = converged[t]
            on_target = torque_in_target_window(torque_val, t, tolerance_pct=tolerance_pct)
            rows.append({
                "target_pct": t,
                "rpm": float(rpm_val),
                "torque": float(torque_val),
                "status": "on_target" if on_target else "measured",
            })
        elif t in unreachable:
            rows.append({
                "target_pct": t,
                "rpm": None,
                "torque": None,
                "status": unreachable[t],
            })
        else:
            rows.append({
                "target_pct": t,
                "rpm": None,
                "torque": None,
                "status": "pending",
            })
    return rows


def _ladder_rpm_step(
    probes: List[DiscoveryProbeRecord],
    current_rpm: float,
    measured_torque: float,
    target_torque: float,
    cfg: DiscoveryConfig,
) -> Tuple[float, dict]:
    """Next ladder RPM from the in-range probe history.

    Readings at or above the over-range ceiling are left out of the fit.
    The first step stays Newtonian until the kept speeds span enough to
    estimate a slope; later steps are capped inside rpm_step_policy.
    """
    ceiling = float(cfg.over_range_torque_pct)
    rpms: List[float] = []
    torques: List[float] = []
    for row in probes:
        try:
            rpm_value = float(row.get("rpm"))  # type: ignore[arg-type]
            torque_value = float(row.get("torque"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if rpm_value <= 0 or torque_value <= 0 or torque_value >= ceiling:
            continue
        rpms.append(rpm_value)
        torques.append(torque_value)
    policy = rpm_step_policy(rpms, torques)
    cap = policy.get("max_step_ratio")
    nxt = suggest_rpm_for_torque_target(
        current_rpm,
        measured_torque,
        target_torque,
        float(policy["n_step"]),
        rpm_min=cfg.rpm_min,
        rpm_max=cfg.rpm_max,
        max_step_ratio=None if cap is None else float(cap),
    )
    return round_rpm_2dp(nxt), policy


def _proposed_ladder_window(
    probes: List[DiscoveryProbeRecord],
    cfg: DiscoveryConfig,
) -> Optional[List[float]]:
    """Torque window from a real fitted slope, or None when the slope is not usable."""
    ceiling = float(cfg.over_range_torque_pct)
    rpms: List[float] = []
    torques: List[float] = []
    for row in probes:
        try:
            rpm_value = float(row.get("rpm"))  # type: ignore[arg-type]
            torque_value = float(row.get("torque"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if rpm_value <= 0 or torque_value <= 0 or torque_value >= ceiling:
            continue
        rpms.append(rpm_value)
        torques.append(torque_value)
    policy = rpm_step_policy(rpms, torques)
    if policy.get("fit_method") not in WINDOW_FIT_METHODS:
        return None
    n_fit = policy.get("n_fit")
    if n_fit is None or float(n_fit) < MIN_STEP_N:
        return None
    proposed = [
        float(target)
        for target in ladder_window_for_n(
            float(n_fit),
            end_torque=float(cfg.surface_torque_ref),
            squeeze_base=float(cfg.squeeze_boundary_base),
        )
    ]
    # Do not move the ladder above a torque this fit cannot reach at rpm_max.
    # Otherwise a very thin, strongly shear-thinning sample abandons 20% for a
    # window the spindle can never enter.
    fit = fit_n_probe(rpms, torques)
    n_reach = float(fit["n_probe"])
    k_coeff = float(fit["k_coeff"])
    if n_reach <= 0.05 or k_coeff <= 0 or not proposed:
        return None
    torque_at_max = k_coeff * (float(cfg.rpm_max) ** n_reach)
    if torque_at_max + float(cfg.ladder_tolerance_pct) < float(proposed[0]):
        return None
    return proposed


def _advance_ladder_window(
    targets: List[float],
    probes: List[DiscoveryProbeRecord],
    revisions: int,
    probes_at_slide: Optional[int],
    cfg: DiscoveryConfig,
) -> Tuple[List[float], int, Optional[int], bool]:
    """Slide the six-rung window at most twice.

    The first slide happens as soon as a real slope snaps to a different window.
    Two probes later, one correction is allowed. A proposal that matches the
    current window does not consume the first revision. After the correction,
    or after that second look leaves the window unchanged, the window is fixed.
    """
    if revisions >= 2:
        return targets, revisions, probes_at_slide, False
    final_chance = (
        revisions == 1
        and probes_at_slide is not None
        and len(probes) - int(probes_at_slide) >= 2
    )
    if revisions == 1 and not final_chance:
        return targets, revisions, probes_at_slide, False
    proposed = _proposed_ladder_window(probes, cfg)
    current = [float(target) for target in targets]
    if proposed is None or proposed == current:
        if final_chance:
            return current, 2, probes_at_slide, False
        return current, revisions, probes_at_slide, False
    return proposed, revisions + 1, len(probes), True


def _hello_probe_rpms(cfg: DiscoveryConfig) -> List[float]:
    """Hello attempts: configured start (5 RPM), then 1 RPM, then the hardware floor."""
    ordered: List[float] = []
    for raw in (cfg.hello_probe_rpm, 1.0, cfg.rpm_min):
        rpm = round_rpm_2dp(
            clamp_hardware_rpm(raw, rpm_min=cfg.rpm_min, rpm_max=cfg.rpm_max)
        )
        if rpm not in ordered:
            ordered.append(rpm)
    return ordered


def _hello_torque_too_high(torque: float, cfg: DiscoveryConfig) -> bool:
    """True when a hello reading is above full scale or the configured ceiling."""
    value = float(torque)
    if value > 100.0:
        return True
    return value >= float(cfg.over_range_torque_pct)


# A reading this close to the floor with a poor stability score is re-measured once.
_THIN_STABILITY_MIN = 0.5
_THIN_NEAR_FLOOR_FACTOR = 2.0


def _probe_stability(probe: ProbeExecutor) -> float:
    try:
        return float(getattr(probe, "last_stability", 1.0))
    except (TypeError, ValueError):
        return 1.0


def _thin_sample_route(
    cell_id: int,
    probe: ProbeExecutor,
    *,
    target_z: float,
    cfg: DiscoveryConfig,
    probes: List[DiscoveryProbeRecord],
    material_label: Optional[str],
    max_screening_rpms: int,
    on_probe: Optional[Callable[[DiscoveryProbeRecord, DiscoveryResult], None]],
    window_fields: Callable[..., dict],
    converged: Dict[float, Tuple[float, float]],
    targets: Sequence[float],
    tolerance_pct: float,
    known_readings: Optional[Dict[float, float]] = None,
) -> DiscoveryResult:
    """Thin-sample route: walk ``rpm_max`` downward in fixed steps, keep speeds >= floor.

    The grid is ``thin_sample_rpm_grid`` (``rpm_max``, ``rpm_max - step``, ...) with as
    many speeds as the screening cap. The walk stops at the first speed whose settled
    torque is below ``cfg.torque_floor_pct`` after one confirming re-measure. Probes
    run in low-signal settle mode when the executor supports it.
    """
    floor_pct = float(cfg.torque_floor_pct)
    grid = thin_sample_rpm_grid(
        cfg.rpm_max,
        max_screening_rpms,
        step=cfg.thin_sample_rpm_step,
        rpm_min=cfg.rpm_min,
    )
    readings: Dict[float, float] = {
        round_rpm_2dp(rpm): float(torque)
        for rpm, torque in (known_readings or {}).items()
    }
    ladder_targets = tuple(float(t) for t in targets)
    unreachable = {
        float(t): "out_of_range" for t in ladder_targets if float(t) not in converged
    }
    base_rungs = _screening_rungs(
        ladder_targets,
        converged,
        tolerance_pct=tolerance_pct,
        unreachable_targets=unreachable,
    )
    converged_rpms = {round_rpm_2dp(pair[0]) for pair in converged.values()}

    def _thin_rungs(rpm_torques: Dict[float, float]) -> List[dict]:
        rows: List[dict] = []
        for rpm in sorted(rpm_torques):
            if rpm in converged_rpms or rpm_torques[rpm] < floor_pct:
                continue
            rows.append(
                {
                    "target_pct": float(rpm_torques[rpm]),
                    "rpm": float(rpm),
                    "torque": float(rpm_torques[rpm]),
                    "status": "low_torque",
                }
            )
        return rows

    def _fields(phase: str, reason: Optional[str] = None) -> dict:
        fields = window_fields(
            converged,
            ladder_targets,
            tolerance_pct=tolerance_pct,
            max_screening_rpms=max_screening_rpms,
            screening_phase=phase,
            unreachable_targets=unreachable,
        )
        fields["screening_rungs"] = list(base_rungs) + _thin_rungs(readings)
        fields["screening_rpms"] = []
        fields["discovery_route"] = "thin_sample"
        fields["torque_floor_pct"] = floor_pct
        if reason:
            fields["ladder_failure_reason"] = reason
        return fields

    def _probe_failed() -> DiscoveryResult:
        return DiscoveryResult(
            rpm=None,
            eta_estimate=None,
            status="probe_failed",
            iterations=len(probes),
            probes=probes,
            target_z_mm=target_z,
            material_label=material_label,
            from_cache=False,
            ladder_status="failed",
            **_fields("probing"),
        )

    def _record(rpm: float, torque: float) -> None:
        record = _append_probe_record(
            probes,
            rpm=rpm,
            torque=torque,
            z_mm=target_z,
            cfg=cfg,
            ladder_target_pct=None,
        )
        _emit_partial(
            on_probe,
            record,
            _build_partial_result(
                probes,
                target_z=target_z,
                material_label=material_label,
                status="ladder_probing",
                extra=_fields("probing"),
            ),
        )

    setter = getattr(probe, "set_low_signal_mode", None)
    if callable(setter):
        setter(True)
    try:
        for rpm in grid:
            stability = 1.0
            if rpm in readings:
                torque = float(readings[rpm])
            else:
                measured = probe(cell_id, target_z, rpm)
                if measured is None:
                    return _probe_failed()
                torque = float(measured)
                stability = _probe_stability(probe)
                _record(rpm, torque)

            sub_floor = torque < floor_pct
            unstable_near_floor = (
                torque < floor_pct * _THIN_NEAR_FLOOR_FACTOR
                and stability < _THIN_STABILITY_MIN
            )
            if sub_floor or unstable_near_floor:
                again = probe(cell_id, target_z, rpm)
                if again is None:
                    return _probe_failed()
                again_f = float(again)
                _record(rpm, again_f)
                # A sub-floor first reading is decided by the independent second one;
                # an unstable near-floor reading is averaged with it.
                torque = again_f if sub_floor else 0.5 * (torque + again_f)

            readings[rpm] = torque
            if torque < floor_pct:
                break
    finally:
        if callable(setter):
            setter(False)

    kept = select_thin_sample_rpms(
        readings,
        floor_pct=floor_pct,
        count=max_screening_rpms,
        rpm_max=cfg.rpm_max,
        step=cfg.thin_sample_rpm_step,
        rpm_min=cfg.rpm_min,
    )
    if not kept:
        reason = f"Torque below {floor_pct:g}% at maximum RPM"
        return DiscoveryResult(
            rpm=None,
            eta_estimate=None,
            status="ladder_under_range",
            iterations=len(probes),
            probes=probes,
            target_z_mm=target_z,
            material_label=material_label,
            from_cache=False,
            ladder_status="failed",
            **_fields("probing", reason),
        )

    n_probe: Optional[float] = None
    is_newtonian: Optional[bool] = None
    path: Optional[str] = None
    if len(kept) >= 2 and (max(kept) / min(kept)) >= MIN_RPM_SPAN_FOR_N:
        fit = fit_n_probe(kept, [readings[rpm] for rpm in kept])
        n_probe = float(fit["n_probe"])
        is_newtonian = is_newtonian_probe(n_probe, threshold=cfg.newtonian_n_threshold)
        path = "newtonian" if is_newtonian else "non_newtonian"

    fields = _fields("speeds_selected")
    fields["screening_rpms"] = [float(rpm) for rpm in kept]
    fields["screening_rungs"] = list(base_rungs) + _thin_rungs(
        {rpm: readings[rpm] for rpm in kept}
    )
    return DiscoveryResult(
        rpm=float(kept[0]),
        eta_estimate=None,
        status="converged",
        iterations=len(probes),
        probes=probes,
        target_z_mm=target_z,
        material_label=material_label,
        from_cache=False,
        n_probe=n_probe,
        is_newtonian=is_newtonian,
        discovery_path=path,  # type: ignore[typeddict-item]
        ladder_status="partial",
        **fields,
    )


def discover_rpm_stage2(
    cell_id: int,
    probe: ProbeExecutor,
    *,
    max_screening_rpms: int = 6,
    eta_guess: Optional[float] = None,
    material_label: Optional[str] = None,
    config: Optional[DiscoveryConfig] = None,
    on_probe: Optional[Callable[[DiscoveryProbeRecord, DiscoveryResult], None]] = None,
) -> DiscoveryResult:
    """
    Stage 2 discovery: 5-point torque ladder, n_probe fit, Option B final RPM, T_top probe.
    """
    cfg = config or default_discovery_config()
    target_z = get_bulk_probe_z(cell_id, offset_mm=cfg.hit_point_offset_mm)
    if target_z is None:
        return _empty_stage2_result(
            cell_id, None, material_label, "uncalibrated_cell"
        )

    probes: List[DiscoveryProbeRecord] = []
    converged: Dict[float, Tuple[float, float]] = {}
    tol = cfg.ladder_tolerance_pct

    # Hello probe: 5 RPM, then 1 RPM, then rpm_min when torque is over the ceiling.
    hello_rpm: Optional[float] = None
    hello_torque: Optional[float] = None
    for candidate_rpm in _hello_probe_rpms(cfg):
        measured = probe(cell_id, target_z, candidate_rpm)
        if measured is None:
            return DiscoveryResult(
                rpm=None,
                eta_estimate=None,
                status="probe_failed",
                iterations=len(probes),
                probes=probes,
                target_z_mm=target_z,
                material_label=material_label,
                from_cache=False,
                ladder_status="failed",
            )
        hello_record = _append_probe_record(
            probes,
            rpm=candidate_rpm,
            torque=measured,
            z_mm=target_z,
            cfg=cfg,
            ladder_target_pct=None,
        )
        _emit_partial(
            on_probe,
            hello_record,
            _build_partial_result(probes, target_z=target_z, material_label=material_label),
        )
        if not _hello_torque_too_high(measured, cfg):
            hello_rpm = candidate_rpm
            hello_torque = float(measured)
            break

    if hello_rpm is None or hello_torque is None:
        return DiscoveryResult(
            rpm=None,
            eta_estimate=None,
            status="ladder_over_range",
            iterations=len(probes),
            probes=probes,
            target_z_mm=target_z,
            material_label=material_label,
            from_cache=False,
            ladder_status="failed",
        )

    last_rpm = hello_rpm
    last_torque = float(hello_torque)
    # Stays Newtonian until rpm_step_policy has a wide enough speed span.
    n_estimate = 1.0
    # The in-range hello reading is the first ladder observation at that RPM.
    reusable_hello: Optional[Tuple[float, float]] = (float(hello_rpm), float(hello_torque))
    hardware_edges: List[dict] = []
    floor_torque: Optional[float] = None
    ceiling_torque: Optional[float] = None
    stop_higher = False
    window_failed = False
    thin_route = False
    failure_reason: Optional[str] = None
    unreachable_targets: Dict[float, str] = {}
    targets: List[float] = [float(t) for t in cfg.ladder_targets]
    window_revisions = 0
    probes_at_slide: Optional[int] = None

    def _window_bounds() -> Tuple[float, float]:
        if not targets:
            return (_SCREENING_LO, _SCREENING_HI)
        return (float(targets[0]), float(targets[-1]))

    def _remember_edge(rpm_value: float, torque_value: float) -> None:
        lo, hi = _window_bounds()
        if not (lo <= float(torque_value) <= hi):
            return
        rounded = round_rpm_2dp(rpm_value)
        if any(abs(float(row["rpm"]) - rounded) < 0.015 for row in hardware_edges):
            return
        if any(abs(float(c_rpm) - rounded) < 0.015 for c_rpm, _ in converged.values()):
            return
        hardware_edges.append(_hardware_edge_rung(rounded, float(torque_value)))

    def _window_has_points() -> bool:
        return bool(converged) or bool(hardware_edges)

    def _window_fields(*args, **kwargs):
        fields = _ladder_fields_from_converged(*args, **kwargs)
        fields["ladder_window_revision"] = int(window_revisions)
        fields["ladder_window_fixed"] = window_revisions >= 2
        return fields

    def _index_after(current: float) -> int:
        for i, item in enumerate(targets):
            if abs(float(item) - float(current)) < 1e-6:
                return i + 1
        return target_index + 1

    # Check if hello reading already establishes hardware limits or hits a target
    if _near_rpm(hello_rpm, cfg.rpm_min):
        floor_torque = float(hello_torque)
        for t_cand in targets:
            t_cand_f = float(t_cand)
            if t_cand_f + tol < float(hello_torque):
                unreachable_targets[t_cand_f] = "out_of_range"
    if _near_rpm(hello_rpm, cfg.rpm_max):
        ceiling_torque = float(hello_torque)
        for t_cand in targets:
            t_cand_f = float(t_cand)
            if t_cand_f - tol > float(hello_torque):
                unreachable_targets[t_cand_f] = "out_of_range"

    matched_hello = assign_ladder_reading(
        converged, targets, hello_rpm, hello_torque, tolerance_pct=tol
    )
    if matched_hello is not None:
        if probes:
            probes[-1]["ladder_target_pct"] = matched_hello
        if matched_hello in unreachable_targets:
            del unreachable_targets[matched_hello]
        reusable_hello = None

    target_index = 0
    while target_index < len(targets):
        target_pct = targets[target_index]
        target = float(target_pct)
        if target in converged or target in unreachable_targets:
            target_index += 1
            continue
        if floor_torque is not None and target + tol < float(floor_torque):
            unreachable_targets[target] = "out_of_range"
            target_index += 1
            continue
        if ceiling_torque is not None and target - tol > float(ceiling_torque):
            unreachable_targets[target] = "out_of_range"
            stop_higher = True
            break
        if window_revisions == 0 and abs(target - float(targets[0])) < 1e-6:
            rpm_seed = round_rpm_2dp(
                initial_rpm_for_discovery(
                    eta_guess,
                    target_torque=target,
                    cold_start_rpm=last_rpm,
                    a_cal=cfg.a_cal,
                    b_cal=cfg.b_cal,
                    reference_torque=cfg.surface_torque_ref,
                    rpm_min=cfg.rpm_min,
                    rpm_max=cfg.rpm_max,
                )
            )
        else:
            rpm_seed, _seed_policy = _ladder_rpm_step(
                probes, last_rpm, last_torque, target, cfg
            )

        rpm = rpm_seed
        hit = False
        abandon_target = False
        skipped_floor = False
        probed_rpm = rpm
        torque = None
        for _ in range(cfg.ladder_max_iterations_per_target):
            probed_rpm = rpm
            reused_hello = (
                reusable_hello is not None and _near_rpm(rpm, reusable_hello[0])
            )
            if reused_hello:
                torque = float(reusable_hello[1])
                reusable_hello = None
                record = next(
                    (
                        row
                        for row in reversed(probes)
                        if _near_rpm(float(row.get("rpm", -1.0)), rpm)
                    ),
                    probes[-1],
                )
                record["ladder_target_pct"] = float(target)
            else:
                torque = probe(cell_id, target_z, rpm)
                if torque is None:
                    return DiscoveryResult(
                        rpm=None,
                        eta_estimate=None,
                        status="probe_failed",
                        iterations=len(probes),
                        probes=probes,
                        target_z_mm=target_z,
                        material_label=material_label,
                        from_cache=False,
                        ladder_status="failed",
                        **_window_fields(
                            converged,
                            targets,
                            tolerance_pct=tol,
                            max_screening_rpms=max_screening_rpms,
                            unreachable_targets=unreachable_targets,
                        ),
                    )
                record = _append_probe_record(
                    probes,
                    rpm=rpm,
                    torque=torque,
                    z_mm=target_z,
                    cfg=cfg,
                    ladder_target_pct=target,
                )

            # Claim / improve any ladder target this reading fits (may reassign).
            matched = assign_ladder_reading(
                converged, targets, rpm, float(torque), tolerance_pct=tol
            )
            if matched is not None:
                last_rpm = round_rpm_2dp(rpm)
                last_torque = float(torque)
                record["ladder_target_pct"] = matched
                if matched in unreachable_targets:
                    del unreachable_targets[matched]

            if _near_rpm(rpm, cfg.rpm_min):
                floor_torque = float(torque)
                for t_cand in targets:
                    t_cand_f = float(t_cand)
                    if t_cand_f + tol < float(torque) and t_cand_f not in converged:
                        unreachable_targets[t_cand_f] = "out_of_range"

            if _near_rpm(rpm, cfg.rpm_max):
                ceiling_torque = float(torque)
                for t_cand in targets:
                    t_cand_f = float(t_cand)
                    if t_cand_f - tol > float(torque) and t_cand_f not in converged:
                        unreachable_targets[t_cand_f] = "out_of_range"

            step_rpm, step_policy = _ladder_rpm_step(
                probes, rpm, float(torque), target, cfg
            )
            new_targets, window_revisions, probes_at_slide, slid = _advance_ladder_window(
                targets, probes, window_revisions, probes_at_slide, cfg
            )
            if slid:
                targets = new_targets
                last_rpm = round_rpm_2dp(rpm)
                last_torque = float(torque)
                matched_slide = assign_ladder_reading(
                    converged, targets, rpm, float(torque), tolerance_pct=tol
                )
                if matched_slide is not None:
                    last_rpm = round_rpm_2dp(rpm)
                    last_torque = float(torque)
                    record["ladder_target_pct"] = matched_slide
                    if matched_slide in unreachable_targets:
                        del unreachable_targets[matched_slide]
                    if abs(float(matched_slide) - float(target)) < 1e-6:
                        hit = True
                if not any(abs(float(item) - float(target)) < 1e-6 for item in targets):
                    abandon_target = True
            extra = _window_fields(
                converged,
                targets,
                tolerance_pct=tol,
                max_screening_rpms=max_screening_rpms,
                unreachable_targets=unreachable_targets,
            )
            if step_policy.get("trusted") and step_policy.get("n_fit") is not None:
                extra["n_probe"] = step_policy["n_fit"]
                n_estimate = float(step_policy["n_step"])
            if len(converged) >= 2:
                fit_pts = list(converged.values())
                fit_r = fit_n_probe(
                    [p[0] for p in fit_pts] + [rpm],
                    [p[1] for p in fit_pts] + [torque],
                )
                extra["n_probe"] = fit_r["n_probe"]
                n_estimate = fit_r["n_probe"]
            _emit_partial(
                on_probe,
                record,
                _build_partial_result(
                    probes,
                    target_z=target_z,
                    material_label=material_label,
                    status="ladder_probing",
                    extra=extra,
                ),
            )

            range_status = check_range_limits(
                torque,
                rpm,
                rpm_min=cfg.rpm_min,
                rpm_max=cfg.rpm_max,
                over_range_torque_pct=cfg.over_range_torque_pct,
                # Stage 2 treats only sub-floor torque at rpm_max as under-range; a
                # thin sample above the floor takes the thin-sample route instead.
                under_range_torque_pct=(
                    float(cfg.torque_floor_pct)
                    if cfg.thin_sample_enabled
                    else cfg.under_range_torque_pct
                ),
            )
            if range_status == "over_range" and target <= targets[0] and not _window_has_points():
                return DiscoveryResult(
                    rpm=None,
                    eta_estimate=None,
                    status="ladder_over_range",
                    iterations=len(probes),
                    probes=probes,
                    target_z_mm=target_z,
                    material_label=material_label,
                    from_cache=False,
                    ladder_status="failed",
                    **_window_fields(
                        converged,
                        targets,
                        tolerance_pct=tol,
                        max_screening_rpms=max_screening_rpms,
                        unreachable_targets=unreachable_targets,
                    ),
                )
            if range_status == "under_range" and target <= targets[0] and not _window_has_points():
                return DiscoveryResult(
                    rpm=None,
                    eta_estimate=None,
                    status="ladder_under_range",
                    iterations=len(probes),
                    probes=probes,
                    target_z_mm=target_z,
                    material_label=material_label,
                    from_cache=False,
                    ladder_status="failed",
                    **_window_fields(
                        converged,
                        targets,
                        tolerance_pct=tol,
                        max_screening_rpms=max_screening_rpms,
                        unreachable_targets=unreachable_targets,
                        ladder_failure_reason=(
                            f"Torque below {float(cfg.torque_floor_pct):g}% at maximum RPM"
                            if cfg.thin_sample_enabled and _near_rpm(rpm, cfg.rpm_max)
                            else None
                        ),
                    ),
                )

            if (
                cfg.thin_sample_enabled
                and _near_rpm(rpm, cfg.rpm_max)
                and is_thin_sample_torque(
                    torque, float(cfg.ladder_targets[0]), tolerance_pct=tol
                )
            ):
                # rpm_max cannot reach more than the first rung: leave the ladder.
                ceiling_torque = float(torque)
                thin_route = True
                break

            if _near_rpm(rpm, cfg.rpm_max) and float(torque) < float(target) - tol:
                _remember_edge(rpm, torque)
                lo, _hi = _window_bounds()
                if float(torque) < lo and not _window_has_points():
                    failure_reason = f"Torque stays below {lo:.0f}% at maximum RPM"
                    window_failed = True
                stop_higher = True
                break
            if _near_rpm(rpm, cfg.rpm_min) and float(torque) > float(target) + tol:
                _remember_edge(rpm, torque)
                _lo, hi = _window_bounds()
                if float(torque) > hi and not _window_has_points():
                    failure_reason = f"Torque stays above {hi:.0f}% at minimum RPM"
                    window_failed = True
                    stop_higher = True
                else:
                    skipped_floor = True
                break

            if target in converged:
                hit = True
                break
            if abandon_target:
                break

            rpm = step_rpm

        if thin_route:
            break

        if (
            not hit
            and not stop_higher
            and not window_failed
            and _near_rpm(rpm, cfg.rpm_max)
            and not _near_rpm(probed_rpm, cfg.rpm_max)
            and torque is not None
            and float(torque) < float(target) - tol
        ):
            rpm = round_rpm_2dp(cfg.rpm_max)
            ceiling_reading = probe(cell_id, target_z, rpm)
            if ceiling_reading is not None:
                torque = float(ceiling_reading)
                ceiling_torque = torque
                rec_ce = _append_probe_record(
                    probes,
                    rpm=rpm,
                    torque=torque,
                    z_mm=target_z,
                    cfg=cfg,
                    ladder_target_pct=target,
                )
                matched_ce = assign_ladder_reading(
                    converged, targets, rpm, float(torque), tolerance_pct=tol
                )
                if matched_ce is not None:
                    last_rpm = rpm
                    last_torque = float(torque)
                    rec_ce["ladder_target_pct"] = matched_ce
                    if matched_ce in unreachable_targets:
                        del unreachable_targets[matched_ce]
                    if abs(float(matched_ce) - float(target)) < 1e-6:
                        hit = True
                for t_cand in targets:
                    t_cand_f = float(t_cand)
                    if t_cand_f - tol > float(torque) and t_cand_f not in converged:
                        unreachable_targets[t_cand_f] = "out_of_range"
                if cfg.thin_sample_enabled and is_thin_sample_torque(
                    torque, float(cfg.ladder_targets[0]), tolerance_pct=tol
                ):
                    thin_route = True
                elif matched_ce is None and torque < float(target) - tol:
                    _remember_edge(rpm, torque)
                    lo, _hi = _window_bounds()
                    if torque < lo and not _window_has_points():
                        failure_reason = f"Torque stays below {lo:.0f}% at maximum RPM"
                        window_failed = True
                    stop_higher = True

        if (
            not hit
            and not stop_higher
            and not window_failed
            and _near_rpm(rpm, cfg.rpm_min)
            and not _near_rpm(probed_rpm, cfg.rpm_min)
            and torque is not None
            and float(torque) > float(target) + tol
        ):
            rpm = round_rpm_2dp(cfg.rpm_min)
            floor_reading = probe(cell_id, target_z, rpm)
            if floor_reading is not None:
                torque = float(floor_reading)
                floor_torque = torque
                rec_fl = _append_probe_record(
                    probes,
                    rpm=rpm,
                    torque=torque,
                    z_mm=target_z,
                    cfg=cfg,
                    ladder_target_pct=target,
                )
                matched_fl = assign_ladder_reading(
                    converged, targets, rpm, float(torque), tolerance_pct=tol
                )
                if matched_fl is not None:
                    last_rpm = rpm
                    last_torque = float(torque)
                    rec_fl["ladder_target_pct"] = matched_fl
                    if matched_fl in unreachable_targets:
                        del unreachable_targets[matched_fl]
                    if abs(float(matched_fl) - float(target)) < 1e-6:
                        hit = True
                for t_cand in targets:
                    t_cand_f = float(t_cand)
                    if t_cand_f + tol < float(torque) and t_cand_f not in converged:
                        unreachable_targets[t_cand_f] = "out_of_range"
                if matched_fl is None and torque > float(target) + tol:
                    _remember_edge(rpm, torque)
                    _lo, hi = _window_bounds()
                    if torque > hi and not _window_has_points():
                        failure_reason = f"Torque stays above {hi:.0f}% at minimum RPM"
                        window_failed = True
                        stop_higher = True
                    else:
                        skipped_floor = True

        if abandon_target:
            target_index = 0
            while target_index < len(targets):
                pending = float(targets[target_index])
                if pending not in converged and pending not in unreachable_targets:
                    break
                target_index += 1
            continue
        if window_failed or stop_higher or thin_route:
            break
        if not hit:
            if skipped_floor or (target in unreachable_targets):
                target_index = _index_after(target)
                continue
            if target <= float(targets[0]) + 1e-6 and not _window_has_points():
                return DiscoveryResult(
                    rpm=None,
                    eta_estimate=None,
                    status="ladder_failed",
                    iterations=len(probes),
                    probes=probes,
                    target_z_mm=target_z,
                    material_label=material_label,
                    from_cache=False,
                    ladder_status="failed",
                    **_window_fields(
                        converged,
                        targets,
                        tolerance_pct=tol,
                        max_screening_rpms=max_screening_rpms,
                        unreachable_targets=unreachable_targets,
                    ),
                )
            target_index = _index_after(target)
            continue
        target_index = _index_after(target)

    if (
        not thin_route
        and cfg.thin_sample_enabled
        and ceiling_torque is not None
        and is_thin_sample_torque(
            ceiling_torque, float(cfg.ladder_targets[0]), tolerance_pct=tol
        )
    ):
        # rpm_max was measured (hello or ladder) and cannot reach past the first rung.
        thin_route = True

    if thin_route:
        known: Dict[float, float] = {}
        if ceiling_torque is not None:
            known[round_rpm_2dp(cfg.rpm_max)] = float(ceiling_torque)
        return _thin_sample_route(
            cell_id,
            probe,
            target_z=target_z,
            cfg=cfg,
            probes=probes,
            material_label=material_label,
            max_screening_rpms=max_screening_rpms,
            on_probe=on_probe,
            window_fields=_window_fields,
            converged=converged,
            targets=targets,
            tolerance_pct=tol,
            known_readings=known,
        )

    if window_failed or (stop_higher and not _window_has_points()):
        lo, hi = _window_bounds()
        reason = failure_reason or f"No RPM reached {lo:.0f}–{hi:.0f}% torque"
        return DiscoveryResult(
            rpm=None,
            eta_estimate=None,
            status="ladder_window_unreachable",
            iterations=len(probes),
            probes=probes,
            target_z_mm=target_z,
            material_label=material_label,
            from_cache=False,
            ladder_status="failed",
            **_window_fields(
                converged,
                targets,
                tolerance_pct=tol,
                max_screening_rpms=max_screening_rpms,
                extra_rungs=hardware_edges,
                screening_phase="probing",
                ladder_failure_reason=reason,
                unreachable_targets=unreachable_targets,
            ),
        )

    if (stop_higher or hardware_edges or unreachable_targets) and _window_has_points():
        span_points = [(float(pair[0]), float(pair[1])) for pair in converged.values()]
        span_points.extend((float(row["rpm"]), float(row["torque"])) for row in hardware_edges)
        n_span = None
        newtonian_span = True
        path_span = "newtonian"
        if len(span_points) >= 2:
            span_fit = fit_n_probe(
                [point[0] for point in span_points],
                [point[1] for point in span_points],
            )
            n_span = span_fit["n_probe"]
            newtonian_span = is_newtonian_probe(n_span, threshold=cfg.newtonian_n_threshold)
            path_span = "newtonian" if newtonian_span else "non_newtonian"
        span_fields = _window_fields(
            converged,
            targets,
            tolerance_pct=tol,
            max_screening_rpms=max_screening_rpms,
            extra_rungs=hardware_edges,
            screening_phase="speeds_selected",
            unreachable_targets=unreachable_targets,
        )
        chosen = span_fields.get("screening_rpms") or []
        return DiscoveryResult(
            rpm=float(chosen[0]) if chosen else None,
            eta_estimate=None,
            status="converged" if chosen else "ladder_window_unreachable",
            iterations=len(probes),
            probes=probes,
            target_z_mm=target_z,
            material_label=material_label,
            from_cache=False,
            n_probe=n_span,
            is_newtonian=newtonian_span,
            discovery_path=path_span,
            ladder_status="partial",
            ladder_failure_reason=None if chosen else (
                failure_reason or f"No RPM reached {_window_bounds()[0]:.0f}–{_window_bounds()[1]:.0f}% torque"
            ),
            **span_fields,
        )

    if len(converged) < cfg.min_ladder_points_for_fit:
        return DiscoveryResult(
            rpm=None,
            eta_estimate=None,
            status="ladder_failed",
            iterations=len(probes),
            probes=probes,
            target_z_mm=target_z,
            material_label=material_label,
            from_cache=False,
            ladder_status="failed",
            **_window_fields(
                converged,
                targets,
                tolerance_pct=tol,
                max_screening_rpms=max_screening_rpms,
                unreachable_targets=unreachable_targets,
            ),
        )

    ladder_rpms = [converged[t][0] for t in sorted(converged.keys())]
    ladder_torques = [converged[t][1] for t in sorted(converged.keys())]
    fit = fit_n_probe(ladder_rpms, ladder_torques)
    n_probe = fit["n_probe"]
    k_coeff = fit["k_coeff"]
    power_law_r2 = fit["r_squared"]

    newtonian = is_newtonian_probe(n_probe, threshold=cfg.newtonian_n_threshold)
    if power_law_r2 < cfg.min_power_law_r_squared:
        newtonian = True

    t_target = t_top_target(
        n_probe,
        newtonian_threshold=cfg.newtonian_n_threshold,
        squeeze_base=cfg.squeeze_boundary_base,
        surface_torque_ref=cfg.surface_torque_ref,
        newtonian_target=cfg.target_torque,
    )
    discovery_path: str = "newtonian" if newtonian else "non_newtonian"

    ladder_status: str = (
        "complete" if len(converged) == len(targets) else "partial"
    )

    # Final RPM convergence toward T_top_target
    if newtonian:
        final_window = cfg.torque_window
        rpm = round_rpm_2dp(
            initial_rpm_for_discovery(
                eta_guess,
                target_torque=cfg.target_torque,
                cold_start_rpm=converged.get(float(targets[0]), (last_rpm, last_torque))[0]
                if float(targets[0]) in converged
                else last_rpm,
                a_cal=cfg.a_cal,
                b_cal=cfg.b_cal,
                reference_torque=cfg.surface_torque_ref,
                rpm_min=cfg.rpm_min,
                rpm_max=cfg.rpm_max,
            )
        )
        n_step = 1.0
    else:
        solved = solve_rpm_for_torque(
            k_coeff,
            n_probe,
            t_target,
            rpm_min=cfg.rpm_min,
            rpm_max=cfg.rpm_max,
        )
        rpm = solved if solved == solved else last_rpm
        final_window = torque_window_for_target(t_target, tolerance_pct=tol)
        n_step = n_probe

    final_rpm: Optional[float] = None
    final_eta: Optional[float] = None
    t_top_measured: Optional[float] = None
    status: str = "max_iter_reached"

    # Deduplication check: if first ladder target is already converged and within final window,
    # skip the T_top convergence loop and use that RPM directly (common for newtonian samples)
    first_target_pct = float(targets[0]) if targets else None
    if first_target_pct is not None and first_target_pct in converged:
        first_converged_rpm, first_converged_torque = converged[first_target_pct]
        if _torque_in_window(first_converged_torque, final_window):
            # Already converged at first target, and it's within our final window - reuse it
            final_rpm = round_rpm_2dp(first_converged_rpm)
            final_eta = None  # Would need to recalculate if needed
            t_top_measured = float(first_converged_torque)
            status = "converged"
            # Skip the convergence loop by using an empty range
            convergence_iterations = 0
        else:
            convergence_iterations = cfg.max_iterations
    else:
        convergence_iterations = cfg.max_iterations

    if convergence_iterations > 0:
        for _ in range(convergence_iterations):
            torque = probe(cell_id, target_z, rpm)
            if torque is None:
                return DiscoveryResult(
                    rpm=None,
                    eta_estimate=None,
                    status="probe_failed",
                    iterations=len(probes),
                    probes=probes,
                    target_z_mm=target_z,
                    material_label=material_label,
                    from_cache=False,
                    n_probe=n_probe,
                    is_newtonian=newtonian,
                    power_law_r2=power_law_r2,
                    discovery_path=discovery_path,
                    T_top_target=t_target,
                    ladder_status=ladder_status,
                    **_window_fields(
                        converged,
                        targets,
                        tolerance_pct=tol,
                        max_screening_rpms=max_screening_rpms,
                        unreachable_targets=unreachable_targets,
                    ),
                )

            record = _append_probe_record(
                probes,
                rpm=rpm,
                torque=torque,
                z_mm=target_z,
                cfg=cfg,
                ladder_target_pct=None,
            )
            _emit_partial(
                on_probe,
                record,
                _build_partial_result(
                    probes,
                    target_z=target_z,
                    material_label=material_label,
                    status="probing",
                    extra={
                        "n_probe": n_probe,
                        "is_newtonian": newtonian,
                        "T_top_target": t_target,
                        "discovery_path": discovery_path,
                        **_window_fields(
                            converged,
                            targets,
                            tolerance_pct=tol,
                            max_screening_rpms=max_screening_rpms,
                            unreachable_targets=unreachable_targets,
                        ),
                    },
                ),
            )

            range_status = check_range_limits(
                torque,
                rpm,
                rpm_min=cfg.rpm_min,
                rpm_max=cfg.rpm_max,
                over_range_torque_pct=cfg.over_range_torque_pct,
                under_range_torque_pct=cfg.under_range_torque_pct,
            )
            if range_status:
                return DiscoveryResult(
                    rpm=None,
                    eta_estimate=None,
                    status=range_status,
                    iterations=len(probes),
                    probes=probes,
                    target_z_mm=target_z,
                    material_label=material_label,
                    from_cache=False,
                    n_probe=n_probe,
                    is_newtonian=newtonian,
                    power_law_r2=power_law_r2,
                    discovery_path=discovery_path,
                    T_top_target=t_target,
                    ladder_status=ladder_status,
                    **_window_fields(
                        converged,
                        targets,
                        tolerance_pct=tol,
                        max_screening_rpms=max_screening_rpms,
                        unreachable_targets=unreachable_targets,
                    ),
                )

            eta_est = record.get("eta_est")
            if _torque_in_window(torque, final_window):
                status = "converged"
                final_rpm = round_rpm_2dp(rpm)
                final_eta = eta_est
                t_top_measured = float(torque)
                break

            if newtonian:
                rpm = round_rpm_2dp(
                    suggest_next_rpm_continuous(
                        rpm,
                        torque,
                        target_torque=cfg.target_torque,
                        rpm_min=cfg.rpm_min,
                        rpm_max=cfg.rpm_max,
                    )
                )
            else:
                rpm = round_rpm_2dp(
                    suggest_rpm_for_torque_target(
                        rpm,
                        torque,
                        t_target,
                        n_step,
                        rpm_min=cfg.rpm_min,
                        rpm_max=cfg.rpm_max,
                    )
                )
        else:
            if probes:
                final_rpm = probes[-1]["rpm"]
                final_eta = probes[-1].get("eta_est")
                t_top_measured = probes[-1]["torque"]

    return DiscoveryResult(
        rpm=final_rpm,
        eta_estimate=final_eta,
        status=status,
        iterations=len(probes),
        probes=probes,
        target_z_mm=target_z,
        material_label=material_label,
        from_cache=False,
        n_probe=n_probe,
        is_newtonian=newtonian,
        power_law_r2=power_law_r2,
        discovery_path=discovery_path,
        T_top_target=t_target,
        T_top=t_top_measured,
        ladder_status=ladder_status,
        **_window_fields(
            converged,
            targets,
            tolerance_pct=tol,
            max_screening_rpms=max_screening_rpms,
            unreachable_targets=unreachable_targets,
        ),
    )
