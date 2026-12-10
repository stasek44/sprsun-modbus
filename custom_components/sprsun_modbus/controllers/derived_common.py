"""Shared stateful trackers, helpers, and ambient filters for controller-derived sensors."""
from __future__ import annotations

from collections.abc import Mapping
import time
from typing import Any

from .models import extract_cache_value

DEFROST_AMBIENT_HOLD_SECONDS = 420.0
DEFROST_AMBIENT_MAX_HOLD_SECONDS = 2700.0
IDLE_AMBIENT_MAX_HOLD_SECONDS = 14400.0
ROLLING_24H_SECONDS = 86400.0
RESTART_RESUME_GRACE_SECONDS = 180.0

OPERATING_STATE_OPTIONS: tuple[str, ...] = (
    "off",
    "idle",
    "heating",
    "cooling",
    "hot_water",
    "heating_hot_water",
    "cooling_hot_water",
    "defrost",
    "antilegionella",
    "alarm",
)


def get_float(data: Mapping[str, Any] | None, key: str) -> float | None:
    """Extract float value from coordinator data or return None."""
    val = extract_cache_value(data, key)
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def get_int(data: Mapping[str, Any] | None, key: str) -> int | None:
    """Extract integer value from coordinator data or return None."""
    val = extract_cache_value(data, key)
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def get_bool(data: Mapping[str, Any] | None, key: str) -> bool | None:
    """Extract boolean value from coordinator data or return None."""
    val = extract_cache_value(data, key)
    if val is None:
        return None
    return bool(val)


def get_bit(data: Mapping[str, Any] | None, key: str, bit: int) -> bool | None:
    """Extract boolean bit from a status/control register word."""
    raw = get_int(data, key)
    if raw is None:
        return None
    return bool(raw & (1 << bit))


def get_filtered_ambient(data: Mapping[str, Any] | None) -> float | None:
    """Return best available outdoor temp (enhanced filtered -> filtered -> raw)."""
    for key in ("ambient_temp_filtered_enhanced", "ambient_temp_filtered", "ambient_temp"):
        val = get_float(data, key)
        if val is not None:
            return val
    return None


def compute_diff(data: Mapping[str, Any] | None, minuend_key: str, subtrahend_key: str) -> float | None:
    """Return rounded difference (minuend - subtrahend) when both inputs are present."""
    val_a = get_float(data, minuend_key)
    val_b = get_float(data, subtrahend_key)
    if val_a is None or val_b is None:
        return None
    return round(val_a - val_b, 2)


def compute_coil_ambient_delta_value(
    data: Mapping[str, Any] | None,
    *,
    is_defrost: bool,
    coil_key: str = "coil_temp",
) -> float | None:
    """Return non-negative outdoor-to-coil frost delta (ambient - coil), 0.0 during defrost."""
    if is_defrost:
        return 0.0
    amb = get_filtered_ambient(data)
    coil = get_float(data, coil_key)
    if amb is None or coil is None:
        return None
    return round(max(0.0, amb - coil), 2)


def interpolate_piecewise_linear(
    x_val: float | None,
    points: list[tuple[float, float]],
) -> float | None:
    """Piecewise-linearly interpolate sorted (x, y) breakpoints with endpoint clamping."""
    if x_val is None or not points:
        return None

    sorted_pts = sorted(points, key=lambda pair: pair[0])
    deduped: list[tuple[float, float]] = []
    for x, y in sorted_pts:
        if deduped and deduped[-1][0] == x:
            deduped[-1] = (x, y)
        else:
            deduped.append((x, y))

    if x_val <= deduped[0][0]:
        return round(deduped[0][1], 1)
    if x_val >= deduped[-1][0]:
        return round(deduped[-1][1], 1)

    for (x0, y0), (x1, y1) in zip(deduped, deduped[1:]):
        if x0 <= x_val <= x1:
            if x1 == x0:
                return round(y1, 1)
            ratio = (x_val - x0) / (x1 - x0)
            return round(y0 + ratio * (y1 - y0), 1)
    return round(deduped[-1][1], 1)


class ActiveDurationTracker:
    """Track elapsed duration (minutes) of an active boolean cycle and hold last value."""

    def __init__(self) -> None:
        self._active_since: float | None = None
        self._last_duration_min: float = 0.0
        self._last_completed_duration_min: float | None = None

    @property
    def last_completed_duration_min(self) -> float | None:
        """Return duration (minutes) of the most recently finished cycle, if any."""
        return self._last_completed_duration_min

    def update(self, is_active: bool | None, now: float) -> float | None:
        """Update cycle state and return current or last completed duration in minutes."""
        if is_active is None:
            return None
        if is_active:
            if self._active_since is None:
                self._active_since = now
            elapsed = round(max(0.0, (now - self._active_since) / 60.0), 1)
            self._last_duration_min = elapsed
            return elapsed
        if self._active_since is not None:
            completed = round(max(0.0, (now - self._active_since) / 60.0), 1)
            self._last_duration_min = completed
            self._last_completed_duration_min = completed
            self._active_since = None
        return self._last_duration_min

    def export_state(self, now: float) -> dict[str, Any]:
        """Serialize cycle duration state for persistent storage."""
        return {
            "active_since": self._active_since,
            "last_duration_min": self._last_duration_min,
            "last_completed_duration_min": self._last_completed_duration_min,
            "last_seen": now,
        }

    def restore_state(self, state: Mapping[str, Any], now: float) -> None:
        """Restore persisted cycle duration state across HA restarts."""
        try:
            self._last_duration_min = max(0.0, float(state.get("last_duration_min", 0.0)))
        except (TypeError, ValueError):
            self._last_duration_min = 0.0

        raw_completed = state.get("last_completed_duration_min")
        self._last_completed_duration_min = None
        if raw_completed is not None:
            try:
                self._last_completed_duration_min = max(0.0, float(raw_completed))
            except (TypeError, ValueError):
                self._last_completed_duration_min = None

        raw_active = state.get("active_since")
        self._active_since = None
        if raw_active is not None:
            try:
                active_since = float(raw_active)
                last_seen = float(state.get("last_seen", now))
            except (TypeError, ValueError):
                return
            if active_since <= now:
                if (now - last_seen) <= RESTART_RESUME_GRACE_SECONDS:
                    self._active_since = active_since
                else:
                    closed_end = min(max(active_since, last_seen), now)
                    completed = round(max(0.0, (closed_end - active_since) / 60.0), 1)
                    self._last_duration_min = completed
                    self._last_completed_duration_min = completed


class DefrostIntervalTracker:
    """Track elapsed time (minutes) since last defrost ended and hold completed interval."""

    def __init__(self) -> None:
        self._last_end_ts: float | None = None
        self._was_active: bool = False
        self._held_interval_min: float = 0.0

    def update(self, is_defrost: bool | None, now: float) -> float | None:
        """Update defrost interval state and return live or held interval in minutes."""
        if is_defrost is None:
            return None
        if is_defrost:
            if not self._was_active:
                if self._last_end_ts is not None:
                    self._held_interval_min = round(max(0.0, (now - self._last_end_ts) / 60.0), 1)
                self._was_active = True
            return self._held_interval_min

        if self._was_active:
            self._last_end_ts = now
            self._was_active = False
            self._held_interval_min = 0.0
            return 0.0

        if self._last_end_ts is not None:
            return round(max(0.0, (now - self._last_end_ts) / 60.0), 1)
        return 0.0

    def export_state(self, now: float) -> dict[str, Any]:
        """Serialize defrost interval state for persistent storage."""
        return {
            "last_end_ts": self._last_end_ts,
            "was_active": self._was_active,
            "held_interval_min": self._held_interval_min,
            "last_seen": now,
        }

    def restore_state(self, state: Mapping[str, Any], now: float) -> None:
        """Restore defrost interval state across HA restarts."""
        raw_end = state.get("last_end_ts")
        self._last_end_ts = None
        if raw_end is not None:
            try:
                end_ts = float(raw_end)
                if end_ts <= now:
                    self._last_end_ts = end_ts
            except (TypeError, ValueError):
                self._last_end_ts = None
        self._was_active = bool(state.get("was_active", False))
        try:
            self._held_interval_min = max(0.0, float(state.get("held_interval_min", 0.0)))
        except (TypeError, ValueError):
            self._held_interval_min = 0.0


class RollingWindowTracker:
    """Track cycle count and active duration (minutes) across a rolling 24h window."""

    def __init__(self) -> None:
        self._intervals: list[tuple[float, float]] = []
        self._active_start: float | None = None

    def _prune(self, now: float) -> float:
        cutoff = now - ROLLING_24H_SECONDS
        self._intervals = [(s, e) for s, e in self._intervals if e > cutoff]
        return cutoff

    def update(self, is_active: bool | None, now: float) -> tuple[int, float] | None:
        """Update rolling 24h interval state and return (count, total_minutes)."""
        if is_active is None:
            if not self._intervals and self._active_start is None:
                return None
            cutoff = self._prune(now)
        else:
            if is_active:
                if self._active_start is None:
                    self._active_start = now
            elif self._active_start is not None:
                if now >= self._active_start:
                    self._intervals.append((self._active_start, now))
                self._active_start = None
            cutoff = self._prune(now)

        count = len(self._intervals) + (1 if self._active_start is not None else 0)
        total_seconds = sum(
            max(0.0, end - max(start, cutoff)) for start, end in self._intervals
        )
        if self._active_start is not None:
            total_seconds += max(0.0, now - max(self._active_start, cutoff))
        return count, round(total_seconds / 60.0, 1)

    def export_state(self, now: float) -> dict[str, Any]:
        """Serialize rolling 24h window state for persistent storage."""
        self._prune(now)
        return {
            "intervals": [[s, e] for s, e in self._intervals],
            "active_start": self._active_start,
            "last_seen": now,
        }

    def restore_state(self, state: Mapping[str, Any], now: float) -> None:
        """Restore persisted rolling 24h window state, guarding against long outages."""
        cutoff = now - ROLLING_24H_SECONDS
        restored: list[tuple[float, float]] = []
        raw_intervals = state.get("intervals", [])
        if isinstance(raw_intervals, list):
            for pair in raw_intervals:
                if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                    continue
                try:
                    start = float(pair[0])
                    end = float(pair[1])
                except (TypeError, ValueError):
                    continue
                if end >= start and end > cutoff and start <= now:
                    restored.append((start, min(end, now)))
        self._intervals = restored

        raw_active = state.get("active_start")
        self._active_start = None
        if raw_active is not None:
            try:
                active_start = float(raw_active)
                last_seen = float(state.get("last_seen", now))
            except (TypeError, ValueError):
                return
            if active_start <= now:
                if (now - last_seen) <= RESTART_RESUME_GRACE_SECONDS:
                    self._active_start = active_start
                else:
                    closed_end = min(max(active_start, last_seen), now)
                    if closed_end > cutoff:
                        self._intervals.append((active_start, closed_end))


class BaseCycleDerivedTracker:
    """Controller-agnostic stateful tracker for ambient filtering, durations, and 24h counters."""

    def __init__(self) -> None:
        """Initialize trackers for ambient defrost filtering and cycle durations."""
        self._last_non_defrost_ambient: float | None = None
        self._held_ambient: float | None = None
        self._was_defrost: bool = False
        self._post_defrost_start_ts: float | None = None
        self._last_ambient_poll_ts: float | None = None
        self._fan_run_after_defrost_s: float = 0.0
        self._enh_last_valid_ambient: float | None = None
        self._enh_held_ambient: float | None = None
        self._enh_was_defrost: bool = False
        self._enh_was_fan_running: bool = True
        self._enh_idle_start_ts: float | None = None
        self._enh_last_poll_ts: float | None = None
        self._enh_fan_run_s: float = 0.0
        self._compressor_duration = ActiveDurationTracker()
        self._defrost_duration = ActiveDurationTracker()
        self._defrost_interval = DefrostIntervalTracker()
        self._defrost_24h = RollingWindowTracker()
        self._compressor_24h = RollingWindowTracker()
        self._heaters_24h = RollingWindowTracker()

    def filter_ambient(
        self,
        raw_amb: float | None,
        *,
        defrost: bool,
        fan_running: bool | None,
        now: float,
    ) -> float | None:
        """Freeze ambient temp during defrost and hold post-defrost for 7m of fan runtime (45m cap)."""
        if raw_amb is None:
            return None

        if defrost:
            if not self._was_defrost:
                self._held_ambient = (
                    self._last_non_defrost_ambient
                    if self._last_non_defrost_ambient is not None
                    else raw_amb
                )
            self._was_defrost = True
            self._post_defrost_start_ts = None
            self._last_ambient_poll_ts = now
            self._fan_run_after_defrost_s = 0.0
            return self._held_ambient

        if self._was_defrost:
            self._was_defrost = False
            self._post_defrost_start_ts = now
            self._last_ambient_poll_ts = now
            self._fan_run_after_defrost_s = 0.0

        if self._post_defrost_start_ts is not None and self._held_ambient is not None:
            dt = max(0.0, now - self._last_ambient_poll_ts) if self._last_ambient_poll_ts is not None else 0.0
            self._last_ambient_poll_ts = now
            # Treat missing fan telemetry as running to preserve wall-clock cooldown on minimal payloads
            fan_is_on = True if fan_running is None else bool(fan_running)
            if fan_is_on:
                self._fan_run_after_defrost_s += dt

            within_fan_window = self._fan_run_after_defrost_s < DEFROST_AMBIENT_HOLD_SECONDS
            within_wall_cap = (now - self._post_defrost_start_ts) < DEFROST_AMBIENT_MAX_HOLD_SECONDS
            if within_fan_window and within_wall_cap and raw_amb > self._held_ambient:
                return self._held_ambient

            self._post_defrost_start_ts = None
            self._last_ambient_poll_ts = None
            self._fan_run_after_defrost_s = 0.0
            self._held_ambient = None

        self._last_non_defrost_ambient = raw_amb
        return raw_amb

    def filter_ambient_enhanced(
        self,
        raw_amb: float | None,
        *,
        defrost: bool,
        fan_running: bool | None,
        now: float,
    ) -> float | None:
        """Filter upward ambient spikes during defrost and idle/standby (fan OFF) with 7m fan cooldown."""
        if raw_amb is None:
            return None

        fan_is_on = True if fan_running is None else bool(fan_running)

        if defrost:
            if not self._enh_was_defrost and self._enh_held_ambient is None:
                self._enh_held_ambient = (
                    self._enh_last_valid_ambient
                    if self._enh_last_valid_ambient is not None
                    else raw_amb
                )
            elif self._enh_held_ambient is None:
                self._enh_held_ambient = raw_amb
            self._enh_was_defrost = True
            self._enh_was_fan_running = False
            self._enh_idle_start_ts = None
            self._enh_last_poll_ts = now
            self._enh_fan_run_s = 0.0
            return self._enh_held_ambient

        self._enh_was_defrost = False

        if not fan_is_on:
            if self._enh_held_ambient is None:
                self._enh_held_ambient = (
                    self._enh_last_valid_ambient
                    if self._enh_last_valid_ambient is not None
                    else raw_amb
                )
            if self._enh_idle_start_ts is None:
                self._enh_idle_start_ts = now
            self._enh_was_fan_running = False
            self._enh_last_poll_ts = now
            self._enh_fan_run_s = 0.0

            # Allow real outdoor cooling during idle while blocking upward heat-soak spikes
            if raw_amb <= self._enh_held_ambient:
                self._enh_held_ambient = raw_amb
                self._enh_last_valid_ambient = raw_amb
                return raw_amb

            if (now - self._enh_idle_start_ts) < IDLE_AMBIENT_MAX_HOLD_SECONDS:
                return self._enh_held_ambient

            # Cap expired after long idle/off: refresh baseline and release
            self._enh_held_ambient = None
            self._enh_idle_start_ts = None
            self._enh_last_valid_ambient = raw_amb
            return raw_amb

        self._enh_idle_start_ts = None

        if self._enh_held_ambient is not None:
            dt = (
                max(0.0, now - self._enh_last_poll_ts)
                if self._enh_was_fan_running and self._enh_last_poll_ts is not None
                else 0.0
            )
            self._enh_was_fan_running = True
            self._enh_last_poll_ts = now
            self._enh_fan_run_s += dt

            if self._enh_fan_run_s < DEFROST_AMBIENT_HOLD_SECONDS and raw_amb > self._enh_held_ambient:
                return self._enh_held_ambient

            self._enh_held_ambient = None
            self._enh_fan_run_s = 0.0
            self._enh_last_poll_ts = None

        self._enh_was_fan_running = True
        self._enh_last_valid_ambient = raw_amb
        return raw_amb

    def compute_cycle_metrics(
        self,
        raw_amb: float | None,
        *,
        defrost: bool | None,
        comp_on: bool | None,
        fan_running: bool | None,
        heaters_on: bool | None,
        now: float,
    ) -> dict[str, Any]:
        """Compute filtered ambient readings, cycle durations, and rolling 24h counters."""
        results: dict[str, Any] = {}
        defrost_flag = bool(defrost)

        amb_filtered = self.filter_ambient(
            raw_amb,
            defrost=defrost_flag,
            fan_running=fan_running,
            now=now,
        )
        if amb_filtered is not None:
            results["ambient_temp_filtered"] = amb_filtered

        amb_filtered_enhanced = self.filter_ambient_enhanced(
            raw_amb,
            defrost=defrost_flag,
            fan_running=fan_running,
            now=now,
        )
        if amb_filtered_enhanced is not None:
            results["ambient_temp_filtered_enhanced"] = amb_filtered_enhanced

        comp_dur = self._compressor_duration.update(comp_on, now)
        if comp_dur is not None:
            results["compressor_last_run_duration"] = comp_dur
        if self._compressor_duration.last_completed_duration_min is not None:
            results["compressor_last_completed_duration"] = (
                self._compressor_duration.last_completed_duration_min
            )

        defr_dur = self._defrost_duration.update(defrost, now)
        if defr_dur is not None:
            results["defrost_last_duration"] = defr_dur

        defr_int = self._defrost_interval.update(defrost, now)
        if defr_int is not None:
            results["defrost_last_interval"] = defr_int

        defrost_stats = self._defrost_24h.update(defrost, now)
        if defrost_stats is not None:
            results["defrost_count_24h"] = defrost_stats[0]
            results["defrost_time_24h"] = defrost_stats[1]

        comp_stats = self._compressor_24h.update(comp_on, now)
        if comp_stats is not None:
            results["compressor_starts_24h"] = comp_stats[0]
            results["compressor_runtime_24h"] = comp_stats[1]

        heater_stats = self._heaters_24h.update(heaters_on, now)
        if heater_stats is not None:
            results["heaters_time_24h"] = heater_stats[1]

        return results

    def export_state(self, now: float | None = None) -> dict[str, Any]:
        """Export rolling 24h counter intervals and cycle duration trackers for persistent storage."""
        ts = time.time() if now is None else float(now)
        return {
            "defrost_24h": self._defrost_24h.export_state(ts),
            "compressor_24h": self._compressor_24h.export_state(ts),
            "heaters_24h": self._heaters_24h.export_state(ts),
            "compressor_duration": self._compressor_duration.export_state(ts),
            "defrost_duration": self._defrost_duration.export_state(ts),
            "defrost_interval": self._defrost_interval.export_state(ts),
        }

    def restore_state(self, state: Mapping[str, Any], now: float | None = None) -> None:
        """Restore persisted rolling 24h counter intervals and cycle duration trackers."""
        if not isinstance(state, Mapping):
            return
        ts = time.time() if now is None else float(now)
        if isinstance(state.get("defrost_24h"), Mapping):
            self._defrost_24h.restore_state(state["defrost_24h"], ts)
        if isinstance(state.get("compressor_24h"), Mapping):
            self._compressor_24h.restore_state(state["compressor_24h"], ts)
        if isinstance(state.get("heaters_24h"), Mapping):
            self._heaters_24h.restore_state(state["heaters_24h"], ts)

        if isinstance(state.get("compressor_duration"), Mapping):
            self._compressor_duration.restore_state(state["compressor_duration"], ts)
        elif self._compressor_24h._intervals or self._compressor_24h._active_start is not None:
            if self._compressor_24h._intervals:
                last_s, last_e = self._compressor_24h._intervals[-1]
                completed = round(max(0.0, (last_e - last_s) / 60.0), 1)
                self._compressor_duration._last_completed_duration_min = completed
                self._compressor_duration._last_duration_min = completed
            if self._compressor_24h._active_start is not None:
                self._compressor_duration._active_since = self._compressor_24h._active_start

        if isinstance(state.get("defrost_duration"), Mapping):
            self._defrost_duration.restore_state(state["defrost_duration"], ts)
        elif self._defrost_24h._intervals or self._defrost_24h._active_start is not None:
            if self._defrost_24h._intervals:
                last_s, last_e = self._defrost_24h._intervals[-1]
                self._defrost_duration._last_duration_min = round(
                    max(0.0, (last_e - last_s) / 60.0), 1
                )
            if self._defrost_24h._active_start is not None:
                self._defrost_duration._active_since = self._defrost_24h._active_start

        if isinstance(state.get("defrost_interval"), Mapping):
            self._defrost_interval.restore_state(state["defrost_interval"], ts)
        elif self._defrost_24h._intervals:
            self._defrost_interval._last_end_ts = self._defrost_24h._intervals[-1][1]
            self._defrost_interval._was_active = self._defrost_24h._active_start is not None
