"""Hardware probe adapter for Discovery Mode (injected callables, no main-loop import)."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Callable, Dict, List, Optional, Tuple

from viscometry.discovery.types import ProbeExecutor

RowResolver = Callable[[int], Tuple[int, int]]
MoveFn = Callable[..., Tuple[float, float, float]]
MeasureFn = Callable[..., Optional[List[Dict[str, Any]]]]

# Discovery settle defaults (relative metrics stay safe across viscosity / n).
DEFAULT_SETTLE_WINDOW = 3
DEFAULT_SETTLE_DRIFT_THRESHOLD = 0.01  # |Δ|/mean over the window
DEFAULT_SETTLE_MIN_TIME_S = 20.0
DEFAULT_SETTLE_PERSISTENCE = 2  # consecutive passing windows
DEFAULT_SETTLE_ABS_NOISE_FLOOR = 0.05  # % torque; raises effective CV at low signal

# Low-signal (thin-sample) mode: near the torque floor the instrument resolution is a
# large fraction of the reading, so settle longer and average over a wider trailing window.
LOW_SIGNAL_SETTLE_MIN_TIME_S = 30.0
LOW_SIGNAL_SETTLE_WINDOW = 5
LOW_SIGNAL_ABS_NOISE_FLOOR = 0.05  # % torque; CV gate becomes max(cv, floor / mean)


def sample_window_should_stop(
    recent_torques: List[float],
    *,
    window_size: int,
    cv_threshold: float,
    duck_ceiling_pct: Optional[float] = None,
    drift_threshold: Optional[float] = None,
    abs_noise_floor: float = 0.0,
) -> bool:
    """Whether the current sample window is enough to end the measurement.

    Stops early only when the window looks stable:
    - CV below an effective threshold (optionally floored by ``abs_noise_floor / mean``)
    - optional relative drift ``|last - first| / mean`` below ``drift_threshold``

    ``duck_ceiling_pct`` is accepted for call-site compatibility; ceiling handling
    lives in the measurement loop.
    """
    del duck_ceiling_pct  # API compat; enforced by the caller / first-sample duck.
    if window_size <= 0 or len(recent_torques) < window_size:
        return False
    window = [float(value) for value in recent_torques[-window_size:]]
    mean = sum(window) / len(window)
    if mean <= 0:
        return False
    variance = sum((value - mean) ** 2 for value in window) / len(window)
    cv = (variance ** 0.5) / mean
    cv_eff = float(cv_threshold)
    floor = float(abs_noise_floor)
    if floor > 0:
        cv_eff = max(cv_eff, floor / mean)
    if cv >= cv_eff:
        return False
    if drift_threshold is not None:
        drift = abs(window[-1] - window[0]) / mean
        if drift >= float(drift_threshold):
            return False
    return True


def mean_torque_from_measurements(measurements: Optional[List[dict]]) -> Optional[float]:
    """Average torque_percent from measure_torque_at_rpm output."""
    if not measurements:
        return None
    values = []
    for row in measurements:
        try:
            t = row.get("torque_percent")
            if t is not None:
                values.append(float(t))
        except (TypeError, ValueError):
            continue
    if not values:
        return None
    return sum(values) / len(values)


def settled_torque_from_measurements(
    measurements: Optional[List[dict]],
    *,
    window_size: int = DEFAULT_SETTLE_WINDOW,
) -> Optional[float]:
    """Mean of the trailing sample window (steady-state estimate), else full mean."""
    if not measurements:
        return None
    values: List[float] = []
    for row in measurements:
        try:
            t = row.get("torque_percent")
            if t is not None:
                values.append(float(t))
        except (TypeError, ValueError):
            continue
    if not values:
        return None
    size = max(1, int(window_size))
    window = values[-size:] if len(values) >= size else values
    return sum(window) / len(window)


def torque_stability_score(
    measurements: Optional[List[dict]],
    *,
    window_size: int = DEFAULT_SETTLE_WINDOW,
    cv_threshold: float = 0.005,
    drift_threshold: float = DEFAULT_SETTLE_DRIFT_THRESHOLD,
) -> float:
    """Return 0..1 stability for the trailing window (1 = settled)."""
    if not measurements:
        return 0.0
    values: List[float] = []
    for row in measurements:
        try:
            t = row.get("torque_percent")
            if t is not None:
                values.append(float(t))
        except (TypeError, ValueError):
            continue
    if not values:
        return 0.0
    size = max(1, int(window_size))
    window = values[-size:] if len(values) >= size else values
    mean = sum(window) / len(window)
    if mean <= 0:
        return 0.0
    variance = sum((value - mean) ** 2 for value in window) / len(window)
    cv = (variance ** 0.5) / mean
    drift = abs(window[-1] - window[0]) / mean if len(window) >= 2 else 0.0
    cv_term = min(1.0, cv / max(float(cv_threshold), 1e-9))
    drift_term = min(1.0, drift / max(float(drift_threshold), 1e-9))
    return max(0.0, 1.0 - 0.5 * (cv_term + drift_term))


@contextmanager
def scoped_measurement_duration(
    measure_module: Any,
    *,
    duration_s: float,
    sample_interval_s: Optional[float] = None,
):
    """Temporarily override MEASUREMENT_DURATION on the orchestrator module."""
    old_duration = getattr(measure_module, "MEASUREMENT_DURATION", None)
    old_interval = getattr(measure_module, "SAMPLE_INTERVAL", None)
    try:
        if old_duration is not None:
            measure_module.MEASUREMENT_DURATION = float(duration_s)
        if sample_interval_s is not None and old_interval is not None:
            measure_module.SAMPLE_INTERVAL = float(sample_interval_s)
        yield
    finally:
        if old_duration is not None:
            measure_module.MEASUREMENT_DURATION = old_duration
        if sample_interval_s is not None and old_interval is not None:
            measure_module.SAMPLE_INTERVAL = old_interval


def make_probe_executor(
    cnc: Any,
    client: Any,
    *,
    measure_torque_fn: MeasureFn,
    measure_module: Any = None,
    measurement_duration_s: Optional[float] = None,
    sample_interval_s: Optional[float] = None,
    duck_torque_pct: Optional[float] = None,
    settle_drift_threshold: float = DEFAULT_SETTLE_DRIFT_THRESHOLD,
    settle_min_time_s: float = DEFAULT_SETTLE_MIN_TIME_S,
    settle_persistence: int = DEFAULT_SETTLE_PERSISTENCE,
    settle_abs_noise_floor: float = DEFAULT_SETTLE_ABS_NOISE_FLOOR,
    settle_window_size: int = DEFAULT_SETTLE_WINDOW,
    low_signal_settle_min_time_s: float = LOW_SIGNAL_SETTLE_MIN_TIME_S,
    low_signal_settle_window_size: int = LOW_SIGNAL_SETTLE_WINDOW,
    low_signal_abs_noise_floor: float = LOW_SIGNAL_ABS_NOISE_FLOOR,
) -> ProbeExecutor:
    """
    Return ProbeExecutor(cell_id, z_mm, rpm) -> settled trailing-window torque %.

    ``probe.set_low_signal_mode(True)`` switches to thin-sample settle settings
    (longer minimum settle time, wider trailing window, absolute noise floor never
    below the low-signal value). Plain callers never need it.

    Caller must position the CNC at (cell, z_mm) before the probe loop.
    Does not modify measure_torque_fn internals; optionally scopes duration globals.
    Discovery probes request drift + min-time settle; Z-scan callers are unchanged.
    """

    low_signal = {"on": False}

    def _effective_settle() -> Tuple[float, float, int]:
        if low_signal["on"]:
            return (
                max(float(settle_min_time_s), float(low_signal_settle_min_time_s)),
                max(float(settle_abs_noise_floor), float(low_signal_abs_noise_floor)),
                max(int(settle_window_size), int(low_signal_settle_window_size)),
            )
        return (
            float(settle_min_time_s),
            float(settle_abs_noise_floor),
            int(settle_window_size),
        )

    def probe(cell_id: int, z_mm: float, rpm: float) -> Optional[float]:
        min_time_s, abs_noise_floor, window_size = _effective_settle()

        @contextmanager
        def _maybe_duration():
            if measurement_duration_s is not None and measure_module is not None:
                with scoped_measurement_duration(
                    measure_module,
                    duration_s=measurement_duration_s,
                    sample_interval_s=sample_interval_s,
                ):
                    yield
            else:
                yield

        with _maybe_duration():
            duck_kw: Dict[str, Any] = {
                "accept_overrange": True,
                "settle_drift_threshold": float(settle_drift_threshold),
                "settle_min_time_s": float(min_time_s),
                "settle_persistence": int(settle_persistence),
                "settle_abs_noise_floor": float(abs_noise_floor),
            }
            if duck_torque_pct is not None and float(duck_torque_pct) > 0:
                duck_kw["duck_above_pct_on_first_sample"] = float(duck_torque_pct)
            measurements = measure_torque_fn(client, rpm, z_mm, **duck_kw)
        torque = settled_torque_from_measurements(
            measurements, window_size=window_size
        )
        probe.last_stability = torque_stability_score(  # type: ignore[attr-defined]
            measurements, window_size=window_size
        )
        return torque

    def set_low_signal_mode(enabled: bool) -> None:
        low_signal["on"] = bool(enabled)

    probe.last_stability = 1.0  # type: ignore[attr-defined]
    probe.set_low_signal_mode = set_low_signal_mode  # type: ignore[attr-defined]
    probe.low_signal_mode = lambda: low_signal["on"]  # type: ignore[attr-defined]
    return probe
