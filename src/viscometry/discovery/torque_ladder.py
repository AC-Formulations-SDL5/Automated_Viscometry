"""Torque-ladder math for Discovery Mode Stage 2 (power-law probe at bulk-offset Z)."""

from __future__ import annotations

import math
from typing import Dict, List, Optional, Sequence, Tuple

LADDER_TARGETS: Tuple[float, ...] = (20.0, 25.0, 30.0, 35.0, 40.0, 45.0)
DEFAULT_MAX_SCREENING_RPMS = 6
MAX_SCREENING_RPMS_LIMIT = 15
DEFAULT_LADDER_TOLERANCE_PCT: float = 2.5
DEFAULT_NEWTONIAN_N_THRESHOLD: float = 0.975
DEFAULT_SQUEEZE_BOUNDARY_BASE: float = 0.6
DEFAULT_SURFACE_TORQUE_REF: float = 50.0
DEFAULT_NEWTONIAN_T_TOP_TARGET: float = 30.0
# Early ladder steps stay Newtonian until the speeds span this much.
MIN_RPM_SPAN_FOR_N: float = 1.5
# Torque must move at least this much across that span before the slope is trusted.
MIN_TORQUE_SPAN_FOR_N: float = 1.05
# Fitted slopes at or below this are too flat to invert safely.
MIN_STEP_N: float = 0.15
CONFIDENT_N_R_SQUARED: float = 0.80
CONFIDENT_N_MIN_POINTS: int = 3
# Two-point and poor fits may multiply RPM by at most this.
MAX_STEP_EXPLORATORY: float = 4.0
# A three-point fit with a real slope may multiply RPM by at most this.
MAX_STEP_CONFIDENT: float = 8.0
# Six rungs, 5% apart. The third is the one predicted to finish the descent at 50%.
LADDER_WINDOW_STEP: float = 5.0
LADDER_WINDOW_COUNT: int = 6
LADDER_WINDOW_LO: float = 20.0
# Stay under the discovery duck threshold (80% on the first sample).
LADDER_WINDOW_HI: float = 75.0
# Window slides use these fits. A flat exploratory step is not a slope.
WINDOW_FIT_METHODS = ("power_law", "capped_early_or_poor_fit")
# Snap a log-ideal to a landed RPM when they are within this relative factor.
SCREENING_SNAP_RATIO: float = 1.15
# Below this rpm_hi/rpm_lo span, do not invent fills — return landed only.
MIN_SCREENING_FILL_SPAN: float = 1.2


def torque_window_for_target(
    target_pct: float,
    *,
    tolerance_pct: float = DEFAULT_LADDER_TOLERANCE_PCT,
) -> Tuple[float, float]:
    """Inclusive torque window for a ladder target (e.g. 30% ± 2.5%)."""
    t = float(target_pct)
    tol = float(tolerance_pct)
    return (t - tol, t + tol)


def torque_in_target_window(
    torque_pct: float,
    target_pct: float,
    *,
    tolerance_pct: float = DEFAULT_LADDER_TOLERANCE_PCT,
) -> bool:
    lo, hi = torque_window_for_target(target_pct, tolerance_pct=tolerance_pct)
    return lo <= float(torque_pct) <= hi


def fit_n_probe(
    rpms: Sequence[float],
    torques: Sequence[float],
    *,
    min_points: int = 2,
) -> Dict[str, float]:
    """
    Fit Torque% ≈ K * RPM^n via log-log linear regression.

    Returns n_probe in [0, 1], k_coeff, r_squared. On failure uses fallback n=0.5.
    """
    points: List[Tuple[float, float]] = []
    for rpm, torque in zip(rpms, torques):
        r = float(rpm)
        t = float(torque)
        if r <= 0 or t <= 0:
            continue
        points.append((math.log(r), math.log(t)))

    if len(points) < min_points:
        return {
            "n_probe": 0.5,
            "k_coeff": 1.0,
            "r_squared": 0.0,
            "fit_method": "fallback_insufficient_points",
        }

    n_pts = len(points)
    sx = sum(x for x, _ in points)
    sy = sum(y for _, y in points)
    sxx = sum(x * x for x, _ in points)
    sxy = sum(x * y for x, y in points)
    denom = n_pts * sxx - sx * sx
    if abs(denom) < 1e-18:
        return {
            "n_probe": 0.5,
            "k_coeff": 1.0,
            "r_squared": 0.0,
            "fit_method": "fallback_degenerate",
        }

    n_probe = (n_pts * sxy - sx * sy) / denom
    log_k = (sy - n_probe * sx) / n_pts
    k_coeff = math.exp(log_k)
    n_probe = max(0.0, min(1.0, float(n_probe)))

    y_mean = sy / n_pts
    ss_tot = sum((y - y_mean) ** 2 for _, y in points)
    ss_res = sum((y - (log_k + n_probe * x)) ** 2 for x, y in points)
    r_squared = 1.0 - (ss_res / ss_tot) if ss_tot > 0 else 0.0

    return {
        "n_probe": float(n_probe),
        "k_coeff": float(k_coeff),
        "r_squared": float(r_squared),
        "fit_method": "log_log_power_law",
    }


def is_newtonian_probe(
    n_probe: float,
    *,
    threshold: float = DEFAULT_NEWTONIAN_N_THRESHOLD,
) -> bool:
    return float(n_probe) >= float(threshold)


def ladder_window_for_n(
    n_probe: float,
    *,
    end_torque: float = DEFAULT_SURFACE_TORQUE_REF,
    squeeze_base: float = DEFAULT_SQUEEZE_BOUNDARY_BASE,
    step: float = LADDER_WINDOW_STEP,
    count: int = LADDER_WINDOW_COUNT,
    torque_lo: float = LADDER_WINDOW_LO,
    torque_hi: float = LADDER_WINDOW_HI,
) -> Tuple[float, ...]:
    """Six torque targets whose third rung should land near ``end_torque`` after descent.

    The anchor is ``end_torque * squeeze_base**n``, snapped to ``step``. The block is
    that anchor minus two steps through plus three steps, shifted so it stays inside
    ``torque_lo``–``torque_hi``. ``n = 1`` reproduces 20–45%.
    """
    n = max(0.0, float(n_probe))
    spacing = float(step)
    n_rungs = max(1, int(count))
    if spacing <= 0:
        spacing = LADDER_WINDOW_STEP
    anchor = float(end_torque) * (float(squeeze_base) ** n)
    snapped = spacing * math.floor((anchor / spacing) + 0.5)
    start = snapped - 2.0 * spacing
    targets = [start + spacing * i for i in range(n_rungs)]
    span = spacing * (n_rungs - 1)
    floor = float(torque_lo)
    ceiling = float(torque_hi)
    if targets[0] < floor:
        targets = [floor + spacing * i for i in range(n_rungs)]
    if targets[-1] > ceiling:
        top_start = ceiling - span
        targets = [top_start + spacing * i for i in range(n_rungs)]
    return tuple(float(t) for t in targets)


def t_top_target(
    n_probe: float,
    *,
    newtonian_threshold: float = DEFAULT_NEWTONIAN_N_THRESHOLD,
    squeeze_base: float = DEFAULT_SQUEEZE_BOUNDARY_BASE,
    surface_torque_ref: float = DEFAULT_SURFACE_TORQUE_REF,
    newtonian_target: float = DEFAULT_NEWTONIAN_T_TOP_TARGET,
) -> float:
    """Target torque at bulk-offset Z before descent."""
    if is_newtonian_probe(n_probe, threshold=newtonian_threshold):
        return float(newtonian_target)
    return float(surface_torque_ref * (squeeze_base ** float(n_probe)))


def suggest_rpm_for_torque_target(
    current_rpm: float,
    measured_torque_pct: float,
    target_torque: float,
    n_probe: float,
    *,
    rpm_min: float,
    rpm_max: float,
    max_step_ratio: Optional[float] = None,
) -> float:
    """n-aware RPM step toward a ladder torque target.

    A slope at or below 0.05 is raised to ``MIN_STEP_N`` so a flat fit still
    moves with the power law. That enlarged step is held to
    ``MAX_STEP_EXPLORATORY`` unless the caller passes a tighter cap.
    """
    from viscometry.discovery.rpm_calibration import clamp_hardware_rpm

    current = float(current_rpm)
    cap = None if max_step_ratio is None else float(max_step_ratio)
    if measured_torque_pct <= 0:
        rpm_raw = current * 2.0
    else:
        ratio = float(target_torque) / float(measured_torque_pct)
        n = float(n_probe)
        if n <= 0.05:
            n = MIN_STEP_N
            if cap is None or cap > MAX_STEP_EXPLORATORY:
                cap = MAX_STEP_EXPLORATORY
        rpm_raw = current * (ratio ** (1.0 / n))
    if cap is not None and cap > 1.0 and current > 0:
        rpm_raw = min(max(rpm_raw, current / cap), current * cap)
    return clamp_hardware_rpm(rpm_raw, rpm_min=rpm_min, rpm_max=rpm_max)


def rpm_step_policy(
    rpms: Sequence[float],
    torques: Sequence[float],
) -> Dict[str, object]:
    """Choose the flow index and RPM-ratio cap for the next ladder step.

    One reading, or a speed span below ``MIN_RPM_SPAN_FOR_N``, stays Newtonian.
    Two in-range readings that already span that much may jump by at most 4×.
    Three or more readings with a decent power-law fit may jump by at most 8×.
    A wide speed span that barely moves torque takes the 4× exploratory step.
    """
    points: List[Tuple[float, float]] = []
    for rpm, torque in zip(rpms, torques):
        speed = float(rpm)
        measured = float(torque)
        if speed > 0 and measured > 0:
            points.append((speed, measured))

    neutral: Dict[str, object] = {
        "n_step": 1.0,
        "max_step_ratio": None,
        "trusted": False,
        "n_fit": None,
        "r_squared": 0.0,
        "fit_method": "newtonian_until_span",
    }
    if len(points) < 2:
        return neutral

    speeds = [speed for speed, _measured in points]
    measured_torques = [measured for _speed, measured in points]
    rpm_span = max(speeds) / min(speeds)
    torque_span = max(measured_torques) / min(measured_torques)
    fit = fit_n_probe(speeds, measured_torques)
    n_fit = float(fit["n_probe"])
    r_squared = float(fit["r_squared"])
    if rpm_span < MIN_RPM_SPAN_FOR_N:
        return {
            **neutral,
            "n_fit": n_fit,
            "r_squared": r_squared,
        }
    if torque_span < MIN_TORQUE_SPAN_FOR_N:
        return {
            "n_step": MIN_STEP_N,
            "max_step_ratio": MAX_STEP_EXPLORATORY,
            "trusted": True,
            "n_fit": n_fit,
            "r_squared": r_squared,
            "fit_method": "exploratory_flat",
        }

    n_step = n_fit if n_fit >= MIN_STEP_N else MIN_STEP_N
    confident = (
        len(points) >= CONFIDENT_N_MIN_POINTS
        and r_squared >= CONFIDENT_N_R_SQUARED
        and n_fit >= MIN_STEP_N
    )
    if confident:
        return {
            "n_step": n_step,
            "max_step_ratio": MAX_STEP_CONFIDENT,
            "trusted": True,
            "n_fit": n_fit,
            "r_squared": r_squared,
            "fit_method": "power_law",
        }
    return {
        "n_step": n_step,
        "max_step_ratio": MAX_STEP_EXPLORATORY,
        "trusted": True,
        "n_fit": n_fit,
        "r_squared": r_squared,
        "fit_method": "capped_early_or_poor_fit",
    }


def solve_rpm_for_torque(
    k_coeff: float,
    n_probe: float,
    target_torque: float,
    *,
    rpm_min: float,
    rpm_max: float,
) -> float:
    """Solve K * RPM^n = target_torque."""
    from viscometry.discovery.rpm_calibration import clamp_hardware_rpm, round_rpm_2dp

    k = float(k_coeff)
    n = float(n_probe)
    t = float(target_torque)
    if k <= 0 or t <= 0:
        return float("nan")
    if n <= 0.05:
        return float("nan")
    rpm = (t / k) ** (1.0 / n)
    return round_rpm_2dp(clamp_hardware_rpm(rpm, rpm_min=rpm_min, rpm_max=rpm_max))


def ladder_target_field_names() -> List[Tuple[str, str]]:
    """Return (rpm_field, torque_field) pairs for ladder targets."""
    return [(f"rpm_{int(t)}", f"torque_{int(t)}") for t in LADDER_TARGETS]


def _pick_logspaced(rpms: Sequence[float], count: int) -> List[float]:
    """Pick ``count`` speeds spaced in log RPM, always keeping both ends.

    ``count <= 0`` returns []. ``count == 1`` returns the speed closest to the
    geometric midpoint of the span (safe for Max speeds = 1).
    """
    ordered = sorted(float(r) for r in rpms if float(r) > 0)
    if count <= 0 or not ordered:
        return []
    if count == 1:
        if len(ordered) == 1:
            return ordered
        log_mid = 0.5 * (math.log(ordered[0]) + math.log(ordered[-1]))
        best = min(ordered, key=lambda r: (abs(math.log(r) - log_mid), r))
        return [best]
    if len(ordered) <= count:
        return ordered
    logs = [math.log(r) for r in ordered]
    targets = [
        logs[0] + (logs[-1] - logs[0]) * (i / (count - 1))
        for i in range(count)
    ]
    chosen: List[float] = []
    for target in targets:
        best_i = min(
            range(len(ordered)),
            key=lambda i: (abs(logs[i] - target), i),
        )
        rpm = ordered[best_i]
        if rpm not in chosen:
            chosen.append(rpm)
            continue
        for i in sorted(range(len(ordered)), key=lambda i: abs(logs[i] - target)):
            if ordered[i] not in chosen:
                chosen.append(ordered[i])
                break
    return sorted(chosen)


def clamp_max_screening_rpms(value: object, *, default: int = DEFAULT_MAX_SCREENING_RPMS) -> int:
    """Clamp the scan cap to 1–15."""
    try:
        n = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        n = int(default)
    return max(1, min(MAX_SCREENING_RPMS_LIMIT, n))


def _logspaced_ideals(rpm_lo: float, rpm_hi: float, count: int) -> List[float]:
    """``count`` geometric speeds from ``rpm_lo`` to ``rpm_hi`` (inclusive)."""
    if count <= 0:
        return []
    lo = float(rpm_lo)
    hi = float(rpm_hi)
    if lo <= 0 or hi <= 0:
        return []
    if count == 1:
        return [lo]
    if hi <= lo:
        return [lo]
    log_lo = math.log(lo)
    log_hi = math.log(hi)
    return [
        math.exp(log_lo + (log_hi - log_lo) * (i / (count - 1)))
        for i in range(count)
    ]


def _snap_ideals_to_landed(
    ideals: Sequence[float],
    landed_rpms: Sequence[float],
    *,
    snap_ratio: float = SCREENING_SNAP_RATIO,
) -> List[float]:
    """Replace ideals with nearby unused landed RPMs when within ``snap_ratio``.

    Exact/near-exact matches are claimed first so a dense landed set cannot
    steal a neighbor's slot (e.g. 0.11 consuming 0.12 before 0.12 snaps).
    """
    ideal_list = [float(v) for v in ideals if float(v) > 0]
    unused = [float(r) for r in landed_rpms if float(r) > 0]
    ratio_cap = max(1.0, float(snap_ratio))
    tight_cap = min(ratio_cap, 1.02)
    chosen: List[Optional[float]] = [None] * len(ideal_list)

    def _claim_pass(max_ratio: float) -> None:
        for index, ideal in enumerate(ideal_list):
            if chosen[index] is not None or ideal <= 0:
                continue
            best: Optional[float] = None
            best_ratio = float("inf")
            for candidate in unused:
                ratio = max(candidate, ideal) / min(candidate, ideal)
                if ratio < best_ratio:
                    best_ratio = ratio
                    best = candidate
            if best is not None and best_ratio <= max_ratio:
                chosen[index] = best
                unused.remove(best)

    _claim_pass(tight_cap)
    _claim_pass(ratio_cap)
    return [
        float(chosen[index]) if chosen[index] is not None else ideal_list[index]
        for index in range(len(ideal_list))
    ]


def _screening_torque_gate_trusted(
    rpms: Sequence[float],
    torques: Sequence[float],
    fit: Dict[str, float],
) -> bool:
    """Whether a power-law prediction is safe enough to drop out-of-window fills."""
    if len(rpms) < 2 or len(torques) < 2:
        return False
    n_probe = float(fit.get("n_probe", 0.0))
    k_coeff = float(fit.get("k_coeff", 0.0))
    if n_probe < MIN_STEP_N or k_coeff <= 0:
        return False
    t_min = min(float(t) for t in torques)
    t_max = max(float(t) for t in torques)
    if t_min <= 0 or (t_max / t_min) < MIN_TORQUE_SPAN_FOR_N:
        return False
    # Non-monotonic / inverted ends make predictions unreliable.
    if float(torques[-1]) + 1e-9 < float(torques[0]):
        return False
    if (
        len(rpms) >= CONFIDENT_N_MIN_POINTS
        and float(fit.get("r_squared", 0.0)) < CONFIDENT_N_R_SQUARED
    ):
        return False
    return True


def select_screening_rpms(
    rungs: Sequence[Dict[str, object]],
    *,
    max_rpms: int = DEFAULT_MAX_SCREENING_RPMS,
    torque_lo: float = 20.0,
    torque_hi: float = 45.0,
    rpm_min: float = 0.1,
    rpm_max: float = 200.0,
) -> List[float]:
    """Choose scan speeds from ladder rungs that landed on target.

    When the cap is at most the number of landed rungs, speeds are log-spaced
    and both ends are kept. When the cap is larger, the span between the
    slowest and fastest landed speeds is filled with log-spaced ideals, each
    snapped to a nearby measured RPM when close enough. A power-law torque
    gate may drop synthetic fills only when the fit is trusted; a flat or
    inverted ladder still keeps the geometric grid. This does not request
    additional probes.
    """
    from viscometry.discovery.rpm_calibration import clamp_hardware_rpm, round_rpm_2dp

    cap = clamp_max_screening_rpms(max_rpms)
    landed: List[Tuple[float, float]] = []
    for row in rungs:
        if not isinstance(row, dict):
            continue
        if str(row.get("status") or "") != "on_target":
            continue
        try:
            rpm = float(row.get("rpm"))  # type: ignore[arg-type]
            torque = float(row.get("torque"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if rpm <= 0 or torque <= 0:
            continue
        landed.append((rpm, torque))
    if not landed:
        return []

    by_rpm: Dict[float, float] = {}
    for rpm, torque in landed:
        by_rpm[round_rpm_2dp(rpm)] = torque
    ordered = sorted(by_rpm.items())
    rpms = [rpm for rpm, _torque in ordered]
    torques = [torque for _rpm, torque in ordered]
    if len(rpms) >= cap:
        return [round_rpm_2dp(rpm) for rpm in _pick_logspaced(rpms, cap)]
    if cap <= 1:
        return [round_rpm_2dp(rpm) for rpm in _pick_logspaced(rpms, 1)]
    if len(rpms) == 1 or rpms[-1] <= rpms[0]:
        return [round_rpm_2dp(rpm) for rpm in rpms]
    span_ratio = float(rpms[-1]) / float(rpms[0])
    if span_ratio < MIN_SCREENING_FILL_SPAN:
        return [round_rpm_2dp(rpm) for rpm in rpms]

    ideals_raw = _logspaced_ideals(rpms[0], rpms[-1], cap)
    ideals = [
        round_rpm_2dp(clamp_hardware_rpm(ideal, rpm_min=rpm_min, rpm_max=rpm_max))
        for ideal in ideals_raw
    ]
    selected = _snap_ideals_to_landed(ideals, rpms)
    selected = sorted({round_rpm_2dp(rpm) for rpm in selected if float(rpm) > 0})

    fit = fit_n_probe(rpms, torques)
    if _screening_torque_gate_trusted(rpms, torques, fit):
        k_coeff = float(fit["k_coeff"])
        n_probe = float(fit["n_probe"])
        landed_set = {round_rpm_2dp(rpm) for rpm in rpms}
        lo = float(torque_lo)
        hi = float(torque_hi)
        gated: List[float] = []
        for rpm in selected:
            rounded = round_rpm_2dp(rpm)
            if rounded in landed_set:
                gated.append(rounded)
                continue
            predicted = k_coeff * (float(rounded) ** n_probe)
            if lo - 1e-6 <= predicted <= hi + 1e-6:
                gated.append(rounded)
        selected = gated

    # Endpoints from the landed span must survive gating / rounding.
    ends = {round_rpm_2dp(rpms[0]), round_rpm_2dp(rpms[-1])}
    selected = sorted(set(selected) | ends)
    if len(selected) > cap:
        return [round_rpm_2dp(rpm) for rpm in _pick_logspaced(selected, cap)]
    return [round_rpm_2dp(rpm) for rpm in selected]


DEFAULT_TORQUE_FLOOR_PCT: float = 1.0
DEFAULT_THIN_SAMPLE_RPM_STEP: float = 10.0


def thin_sample_rpm_grid(
    rpm_max: float,
    count: int,
    *,
    step: float = DEFAULT_THIN_SAMPLE_RPM_STEP,
    rpm_min: float = 0.1,
) -> List[float]:
    """Thin-sample walk order: ``rpm_max``, then ``step`` lower, for ``count`` speeds.

    ``count`` is clamped like the screening cap (1-15). The grid is returned
    highest first and stops before it would drop to ``rpm_min`` or below.
    """
    from viscometry.discovery.rpm_calibration import round_rpm_2dp

    top = float(rpm_max)
    spacing = float(step)
    if top <= 0 or spacing <= 0:
        return []
    floor = float(rpm_min)
    grid: List[float] = []
    for index in range(clamp_max_screening_rpms(count)):
        rpm = round_rpm_2dp(top - spacing * index)
        if rpm <= floor and index > 0:
            break
        if rpm <= 0:
            break
        grid.append(rpm)
    return grid


def is_thin_sample_torque(
    ceiling_torque: Optional[float],
    first_target_pct: float,
    *,
    tolerance_pct: float = DEFAULT_LADDER_TOLERANCE_PCT,
) -> bool:
    """True when the ``rpm_max`` reading cannot support more than the first rung.

    At or below ``first_target + tolerance`` no lower speed can reach any rung
    above the first one, so the ladder is replaced by the thin-sample route.
    """
    if ceiling_torque is None:
        return False
    try:
        reading = float(ceiling_torque)
    except (TypeError, ValueError):
        return False
    return reading <= float(first_target_pct) + float(tolerance_pct) + 1e-9


def select_thin_sample_rpms(
    readings: Dict[float, float],
    *,
    floor_pct: float = DEFAULT_TORQUE_FLOOR_PCT,
    count: int = DEFAULT_MAX_SCREENING_RPMS,
    rpm_max: float = 200.0,
    step: float = DEFAULT_THIN_SAMPLE_RPM_STEP,
    rpm_min: float = 0.1,
) -> List[float]:
    """Speeds from the thin-sample grid that read at or above ``floor_pct``.

    Walks the grid from ``rpm_max`` downward and stops at the first speed that is
    missing or below the floor (torque falls with speed, so lower speeds are lower
    still). Returns the kept speeds in ascending order.
    """
    from viscometry.discovery.rpm_calibration import round_rpm_2dp

    measured = {round_rpm_2dp(float(r)): float(t) for r, t in readings.items()}
    kept: List[float] = []
    for rpm in thin_sample_rpm_grid(rpm_max, count, step=step, rpm_min=rpm_min):
        torque = measured.get(rpm)
        if torque is None or torque < float(floor_pct):
            break
        kept.append(rpm)
    return sorted(kept)
