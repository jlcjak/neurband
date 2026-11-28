"""Deterministic compound gesture Finite State Machine (FSM) for the drawing app.

Sits on top of 50 Hz atomic class probabilities + TableSlideTracker kinematics so:
  - Double-tap gestures (index_tap, thumb_tap, two_finger_tap) fire crisp single events
    ('cycle_tool', 'cycle_color', 'undo') with zero neural sequence-length brittleness.
  - Gesture #1 (brush_size) disambiguates cleanly from Gesture #2 (cycle_tool):
      * 2x index_tap + lift (no index_press within index_hold_disambig_s) -> 'cycle_tool'
      * 2x index_tap + hold index_press -> 'brush_size' (forward/back table slide dy_m
        adjusts brush size continuously until index_press is released).
  - Held gestures (three_pinch, all_press, pen_hover, pen_draw) enter/exit with clean
    hysteresis & debounce and route IMU wrist-roll (zoom) or flat-table slide deltas.
  - PEN_HOVER <-> PEN_DRAW transitions seamlessly without losing hover lock or cursor position,
    and reports normalized volar EMG RMS as continuous pen pressure (0..1).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Dict, List, Optional

import numpy as np

from .schema import CLASS_INDEX, CLASS_NAMES


@dataclass
class FSMConfig:
    # Sticky hysteresis probabilities for held states (explicit REST-return to prevent mode-chatter!)
    enter_prob: float = 0.58
    exit_prob: float = 0.15           # safety floor if probabilities disperse completely
    rest_exit_prob: float = 0.60      # must genuinely return to REST to exit a locked held mode
    fast_rest_exit_prob: float = 0.82 # crisp 80 ms release when hand clearly relaxes to >82% REST
    mode_switch_rest_s: float = 0.22  # confirmed IDLE gap before switching to a different held mode or tapping
    # Tap detection (handles both fast ~100 ms and slow ~500 ms double-taps via valley re-arming)
    tap_prob: float = 0.48
    tap_min_gap_s: float = 0.085      # minimum time between two distinct taps
    double_tap_window_s: float = 0.55 # max time between tap 1 and tap 2
    tap_cooldown_s: float = 0.50      # refractory period after firing a double-tap event
    # Disambiguation between 2x index_tap + lift (cycle_tool) vs 2x index_tap + hold press (brush_size)
    index_hold_disambig_s: float = 0.28
    require_double_tap_for_brush_size: bool = True
    # Debounce frames (at 50 Hz -> 1 frame = 20 ms)
    hold_enter_frames: int = 3        # 60 ms to enter a held state
    hold_exit_frames: int = 8         # 160 ms sticky release confirmation (stops mid-hold dropouts!)
    draw_enter_frames: int = 2        # 40 ms crisp pen-down latency from pen_hover
    draw_exit_frames: int = 3         # 60 ms stable pen-up latency back to pen_hover
    # Optional EMG-pressure normalization while in pen_draw (uV RMS -> 0..1)
    pressure_min_uv: float = 15.0
    pressure_max_uv: float = 150.0
    # Brush size (table forward/back slide) & Zoom (wrist roll) gains
    brush_size_per_m: float = 450.0   # px of brush size per meter of forward/back table slide
    zoom_per_deg: float = 0.006       # log-zoom factor per degree of wrist roll

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "FSMConfig":
        valid = {k: v for k, v in (d or {}).items() if k in cls.__dataclass_fields__}
        return cls(**valid)


HELD_MODES = ("index_press", "three_pinch", "all_press", "pen_hover", "pen_draw")
# two_finger_tap (undo) disabled per user feedback: conflated with index_tap double-taps
TAP_EVENT_MAP = {
    "index_tap": "cycle_tool",
    "thumb_tap": "cycle_color",
}


class GestureFSM:
    """Stateful 50 Hz compound gesture decoder with sticky held-mode hysteresis & explicit rest-exit."""

    def __init__(self, cfg: Optional[FSMConfig] = None):
        self.cfg = cfg or FSMConfig()
        self.reset()

    def reset(self) -> None:
        self.mode = "idle"  # idle | pen_hover | pen_draw | pan | brush_size | zoom
        self._active_class = "rest"
        self._last_held_family = ""
        self._switch_lock_until = -10.0
        self._cand_class = "rest"
        self._cand_count = 0
        self._exit_count = 0
        self._idx_dt_pending_until = -10.0
        self._idx_press_frames = 0
        # Per-tap-class state: in_burst, burst_peak, last_t, count, cooldown
        self._tap_state: Dict[str, dict] = {
            k: {"in_burst": False, "burst_peak": 0.0, "last_t": -10.0, "count": 0, "cooldown": -10.0}
            for k in TAP_EVENT_MAP
        }
        self._smooth_probs = np.zeros(len(CLASS_NAMES), dtype=np.float32)
        self._smooth_probs[0] = 1.0
        self._t = 0.0

    def update_config(self, patch: dict) -> None:
        cur = self.cfg.to_dict()
        cur.update(patch)
        self.cfg = FSMConfig.from_dict(cur)

    def _class_to_mode(self, cname: str) -> str:
        return {
            "rest": "idle",
            "index_press": "brush_size",
            "three_pinch": "zoom",
            "all_press": "pan",
            "pen_hover": "pen_hover",
            "pen_draw": "pen_draw",
        }.get(cname, "idle")

    @staticmethod
    def _family(cname: str) -> str:
        if cname in ("pen_hover", "pen_draw"):
            return "pen"
        return cname

    def step(
        self,
        probs: np.ndarray,
        imu_delta: Dict[str, float],
        rms_uv: Optional[np.ndarray] = None,
        dt_s: float = 0.020,
    ) -> dict:
        """Advance FSM by one 20 ms tick and return structured drawing-app control output."""
        self._t += float(dt_s)
        cfg = self.cfg
        p = np.asarray(probs, dtype=np.float32)
        # Smooth EMA for steady held states (raw p used for sharp taps!)
        self._smooth_probs = 0.45 * p + 0.55 * self._smooth_probs

        events: List[str] = []

        # 1) Detect double-taps (only when idle or hovering, and outside post-release refractory window)
        allow_taps = self.mode in ("idle", "pen_hover") and (self._t >= self._switch_lock_until)
        for tap_cls, evt_name in TAP_EVENT_MAP.items():
            idx = CLASS_INDEX[tap_cls]
            st = self._tap_state[tap_cls]
            if self._t < st["cooldown"]:
                st["in_burst"] = False
                st["burst_peak"] = 0.0
                continue
            prob_tap = float(p[idx])
            if allow_taps and not st["in_burst"] and prob_tap >= cfg.tap_prob:
                st["in_burst"] = True
                st["burst_peak"] = prob_tap
                if (self._t - st["last_t"]) >= cfg.tap_min_gap_s:
                    if st["count"] == 1 and (self._t - st["last_t"]) <= cfg.double_tap_window_s:
                        if tap_cls == "index_tap" and cfg.require_double_tap_for_brush_size:
                            self._idx_dt_pending_until = self._t + cfg.index_hold_disambig_s
                            self._idx_press_frames = 0
                        else:
                            events.append(evt_name)
                        st["count"] = 0
                        st["cooldown"] = self._t + cfg.tap_cooldown_s
                    else:
                        st["count"] = 1
                    st["last_t"] = self._t
            elif st["in_burst"]:
                if prob_tap > st["burst_peak"]:
                    st["burst_peak"] = prob_tap
                # Valley re-arm: re-arm as soon as prob drops below threshold OR drops 0.14 below local peak
                if prob_tap < cfg.tap_prob * 0.65 or prob_tap < (st["burst_peak"] - 0.14):
                    st["in_burst"] = False
                    st["burst_peak"] = 0.0
            # Expire stale single tap
            if st["count"] == 1 and (self._t - st["last_t"]) > cfg.double_tap_window_s:
                st["count"] = 0

        # 1b) Resolve pending 2x index_tap: sustained index_press -> brush_size; lift/timeout -> cycle_tool
        if self._idx_dt_pending_until > 0.0:
            p_ip = float(self._smooth_probs[CLASS_INDEX["index_press"]])
            if p_ip >= min(cfg.enter_prob, 0.50):
                self._idx_press_frames += 1
            else:
                self._idx_press_frames = 0

            if self._idx_press_frames >= 2:
                self._idx_dt_pending_until = -10.0
                self._idx_press_frames = 0
                self._active_class = "index_press"
                self._cand_class = "rest"
                self._cand_count = 0
                self._exit_count = 0
            elif self._t >= self._idx_dt_pending_until:
                self._idx_dt_pending_until = -10.0
                self._idx_press_frames = 0
                events.append("cycle_tool")

        # 2) Sticky held-state transitions: require explicit REST-exit before switching unrelated modes!
        #    Once locked in zoom/pan/brush_size/pen, NEVER teleport into another held mode just because a
        #    competing held class flickered while p_rest is still low — wait for real relaxation to REST!
        p_rest = float(self._smooth_probs[0])
        p_hover = float(self._smooth_probs[CLASS_INDEX["pen_hover"]])
        p_draw = float(self._smooth_probs[CLASS_INDEX["pen_draw"]])
        p_ip = float(self._smooth_probs[CLASS_INDEX["index_press"]])

        if self._active_class in ("pen_hover", "pen_draw"):
            # Biologically, pressing the index tip down during pen_hover activates both pen_draw & index_press!
            p_draw_eff = p_draw + 0.85 * p_ip
            p_pen = p_hover + p_draw_eff
            # Exit the pen family only on sustained REST return (crisp 80 ms when >0.82, 160 ms when >0.60)
            if p_rest >= cfg.fast_rest_exit_prob:
                self._exit_count += 2
            elif (p_rest >= cfg.rest_exit_prob and p_pen < 0.45) or (p_pen < cfg.exit_prob and p_rest >= 0.35):
                self._exit_count += 1
            else:
                self._exit_count = 0

            if self._exit_count >= cfg.hold_exit_frames:
                self._last_held_family = "pen"
                self._switch_lock_until = self._t + cfg.mode_switch_rest_s
                self._active_class = "rest"
                self._exit_count = 0
                self._cand_count = 0
            else:
                # Seamless hover <-> draw transition inside the sticky pen session
                if self._active_class == "pen_hover" and p_draw_eff >= 0.35 and p_draw_eff >= 0.70 * p_hover:
                    if self._cand_class == "pen_draw":
                        self._cand_count += 1
                    else:
                        self._cand_class, self._cand_count = "pen_draw", 1
                    if self._cand_count >= cfg.draw_enter_frames:
                        self._active_class = "pen_draw"
                        self._cand_count = 0
                elif self._active_class == "pen_draw" and p_hover >= 0.45 and p_hover > 1.25 * p_draw_eff:
                    if self._cand_class == "pen_hover":
                        self._cand_count += 1
                    else:
                        self._cand_class, self._cand_count = "pen_hover", 1
                    if self._cand_count >= cfg.draw_exit_frames:
                        self._active_class = "pen_hover"
                        self._cand_count = 0
                else:
                    self._cand_count = 0
        else:
            if self._active_class != "rest":
                cur_p = float(self._smooth_probs[CLASS_INDEX[self._active_class]])
                # Explicit REST-exit: stay locked in zoom/pan/brush_size until hand genuinely relaxes to REST!
                if p_rest >= cfg.fast_rest_exit_prob:
                    self._exit_count += 2
                elif (p_rest >= cfg.rest_exit_prob and cur_p < 0.45) or (cur_p < cfg.exit_prob and p_rest >= 0.35):
                    self._exit_count += 1
                else:
                    self._exit_count = 0

                if self._exit_count >= cfg.hold_exit_frames:
                    self._last_held_family = self._family(self._active_class)
                    self._switch_lock_until = self._t + cfg.mode_switch_rest_s
                    self._active_class = "rest"
                    self._exit_count = 0

            if self._active_class == "rest":
                best_c, best_p = "rest", 0.0
                for cname in HELD_MODES:
                    if cname == "index_press" and cfg.require_double_tap_for_brush_size:
                        continue  # requires 2x index_tap + hold index_press (handled in 1b)
                    # Prevent instant teleporting into a DIFFERENT held mode right after exiting another
                    if self._t < self._switch_lock_until and self._family(cname) != self._last_held_family:
                        continue
                    cp = float(self._smooth_probs[CLASS_INDEX[cname]])
                    if cp > best_p:
                        best_c, best_p = cname, cp
                if best_p >= cfg.enter_prob:
                    if best_c == self._cand_class:
                        self._cand_count += 1
                    else:
                        self._cand_class, self._cand_count = best_c, 1
                    if self._cand_count >= cfg.hold_enter_frames:
                        self._active_class = best_c
                        self._cand_count = 0
                        self._exit_count = 0
                else:
                    self._cand_class, self._cand_count = "rest", 0

        prev_mode = self.mode
        self.mode = self._class_to_mode(self._active_class)
        mode_changed = self.mode != prev_mode

        # 3) Route IMU kinematics according to active mode
        dx_px = 0.0
        dy_px = 0.0
        pan_dx_px = 0.0
        pan_dy_px = 0.0
        brush_delta = 0.0
        zoom_delta = 0.0
        pressure = 0.0

        if self.mode in ("pen_hover", "pen_draw"):
            dx_px = float(imu_delta.get("dx_px", 0.0))
            dy_px = float(imu_delta.get("dy_px", 0.0))
            if self.mode == "pen_draw":
                if rms_uv is not None and len(rms_uv) == 8:
                    mean_rms = float(np.mean(rms_uv))
                    span = max(1.0, cfg.pressure_max_uv - cfg.pressure_min_uv)
                    pressure = float(np.clip((mean_rms - cfg.pressure_min_uv) / span, 0.12, 1.0))
                else:
                    pressure = 0.65
        elif self.mode == "pan":
            pan_dx_px = float(imu_delta.get("pan_dx_px", 0.0))
            pan_dy_px = float(imu_delta.get("pan_dy_px", 0.0))
        elif self.mode == "brush_size":
            # Forward on table (+dy_m) increases brush size; back (-dy_m) decreases brush size
            brush_delta = float(imu_delta.get("dy_m", 0.0)) * cfg.brush_size_per_m
        elif self.mode == "zoom":
            zoom_delta = float(imu_delta.get("roll_deg", 0.0)) * cfg.zoom_per_deg

        top_idx = int(np.argmax(self._smooth_probs))
        return {
            "mode": self.mode,
            "mode_changed": mode_changed,
            "active_class": self._active_class,
            "top_class": CLASS_NAMES[top_idx],
            "top_prob": round(float(self._smooth_probs[top_idx]), 3),
            "probs": [round(float(v), 3) for v in self._smooth_probs],
            "events": events,
            "dx": round(dx_px, 2),
            "dy": round(dy_px, 2),
            "pan_dx": round(pan_dx_px, 2),
            "pan_dy": round(pan_dy_px, 2),
            "brush_delta": round(brush_delta, 3),
            "zoom_delta": round(zoom_delta, 4),
            "pressure": round(pressure, 3),
            "stationary": bool(imu_delta.get("stationary", True)),
            "vel_mps": round(float(imu_delta.get("vel_mps", 0.0)), 3),
        }
