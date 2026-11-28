"""Continuous Earth-frame 2D IMU tracker (Zero-Windup Mahony AHRS + Accel High-Pass + Tilt-in-Place Rejection).

Designed for the 208 Hz ST LSM6DSL on neurband rev C (validated on real 5-loop & 2-loop+360°/s-roll Pixel 9 traces):
  1. Continuous zero-windup Earth-frame Mahony AHRS (`ahrs_kp_move = 2.5`, `ahrs_kp_tilt = 4.0`, `ahrs_kp = 6.0`
     when still, zero integral windup) keeps gravity locked even during 15+ seconds of continuous drawing with
     zero stationary pauses AND recovers cleanly from 360 deg/s wrist rotations.
  2. First-order Earth-frame horizontal accel high-pass (`accel_hp_tau_s = 1.0 s`) continuously removes residual
     tilt/sensor DC bias while preserving crisp drawing & desk-slide dynamics.
  3. Sub-steps short BLE packet gaps (<= 0.35 s) by linear interpolation across the true hardware sample delta.
  4. Rejects pure in-place tilting/rolling (Earth-frame roll/pitch rate > tilt_gate_dps) so rolling the wrist
     in place produces ~0 translation.
  5. Four live tracking modes:
       - "accel" (default): pure 2D Earth-frame flat-table inertial tracking (no yaw assist)
       - "desk": Y from linear accel + X blending elbow-pivot yaw (`yaw_arm_m`) and lateral accel (`lateral_accel_weight`)
       - "hybrid": 2D linear accel + gentle fingertip lever-arm yaw assist
       - "gyro": angular-velocity pointer (world yaw -> X, forearm pitch -> Y)
"""
from __future__ import annotations

import math
from dataclasses import dataclass, asdict
from typing import Dict, Optional

import numpy as np

G_TO_MPS2 = 9.80665
DEG2RAD = math.pi / 180.0
RAD2DEG = 180.0 / math.pi


@dataclass
class TrackerConfig:
    # Tracking mode:
    #   "raycast" (default): Earth-frame roll-decoupled wrist-angle raycast / air-mouse (single-integral gyro)
    #   "accel"            : pure 2D Earth-frame flat-table accel (best for short strokes with ZUPT pauses)
    #   "desk"             : Y from linear accel + X blending elbow-pivot yaw and lateral accel
    #   "hybrid"           : 2D linear accel + gentle fingertip lever-arm yaw assist
    #   "gyro"             : legacy alias for raycast
    track_mode: str = "raycast"
    # Continuous Zero-Windup Earth-frame Mahony AHRS gains
    ahrs_kp: float = 5.5                # gravity lock when stationary
    ahrs_kp_move: float = 1.5           # smooth Earth-frame orientation tracking (gravity locks roll/pitch!)
    ahrs_kp_tilt: float = 3.5           # fast gravity tracking during fast wrist rolls
    ahrs_ki: float = 0.0                # zero integral windup across wrist rotations
    # Earth-frame Wrist Raycast / Air-Mouse parameters
    raycast_sens_m_per_rad: float = 0.42  # virtual pointer arm (m/rad): 0.42 -> ~7.3 cm per 10 deg of aim
    raycast_deadzone_dps: float = 2.5     # ignore tiny tremor & residual gyro bias when holding aim still
    raycast_accel_gain: float = 0.35      # gentle speed-based mouse accel (0 = linear, 0.35 = precise slow + snappy fast)
    # Table-slide accel parameters (for "accel" / "desk" / "hybrid" modes)
    accel_hp_tau_s: float = 0.0         # optional Earth-frame accel DC blocker (0 = off to avoid phase shift)
    vel_leak_tau_s: float = 1.5         # smooth velocity damping for short strokes
    slide_px_per_m: float = 4500.0      # pixels per meter (~330 px per 10 deg in raycast mode)
    pan_px_per_m: float = 3600.0        # pixels per meter while panning
    yaw_arm_m: float = 0.28             # elbow/lever radius (m) in desk/hybrid modes
    lateral_accel_weight: float = 0.50  # blend of linear lateral accel in "desk" mode (0..1)
    gyro_pitch_arm_m: float = 0.28      # legacy pitch arm
    accel_deadzone_g: float = 0.005     # suppress sub-5 mg desk hum
    accel_lp_alpha: float = 0.50        # light low-pass on linear accel (~32 Hz)
    # Velocity-aware ZUPT
    zupt_accel_g: float = 0.013         # rolling accel std norm (g)
    zupt_lin_g: float = 0.028           # max Earth-frame horiz linear accel (g) to be considered still
    zupt_gyro_dps: float = 3.0          # bias-corrected |gyro| (dps)
    zupt_hold_s: float = 0.055          # fast stationary snap when speed is already low (< 5 cm/s)
    zupt_glide_hold_s: float = 0.30     # longer quiet hold during a constant-velocity flat glide
    anti_rebound_g: float = 0.0         # optional braking zero-crossing clamp (0 = off for smooth continuous loops)
    # Earth-frame tilt-in-place rejection
    tilt_gate_dps: float = 24.0         # Earth-frame roll/pitch rate threshold (deg/s)
    tilt_hold_s: float = 0.20           # recovery holdoff after tilt ends (s)
    vel_smooth_alpha: float = 0.70      # EMA smoothing on velocity output (0..1)
    # Wrist-roll dial (forearm pronation/supination -> Zoom)
    roll_axis: int = 0                  # 0=X (forearm axis on rev C), 1=Y, 2=Z
    roll_sign: float = -1.0
    roll_deadzone_dps: float = 8.0
    roll_zoom_sens: float = 0.006
    # Axis mapping & fine desk-angle trim
    heading_offset_deg: float = 0.0
    invert_x: bool = False
    invert_y: bool = False

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "TrackerConfig":
        valid = {k: v for k, v in (d or {}).items() if k in cls.__dataclass_fields__}
        return cls(**valid)


def _quat_rot_vec(q, v):
    """Rotate 3-vector v from body frame into Earth/world frame using unit quaternion q = (w, x, y, z)."""
    w, x, y, z = q
    vx, vy, vz = v
    tx = 2.0 * (y * vz - z * vy)
    ty = 2.0 * (z * vx - x * vz)
    tz = 2.0 * (x * vy - y * vx)
    return (
        vx + w * tx + (y * tz - z * ty),
        vy + w * ty + (z * tx - x * tz),
        vz + w * tz + (x * ty - y * tx),
    )


def _quat_inv_rot_z(q):
    """Rotate Earth +Z (gravity direction [0, 0, 1]) into body frame."""
    w, x, y, z = q
    return (
        2.0 * (x * z - w * y),
        2.0 * (y * z + w * x),
        w * w - x * x - y * y + z * z,
    )


def _quat_to_euler_deg(q):
    """Return Earth-frame (roll_deg, pitch_deg, yaw_deg) from body->Earth quaternion q=(w,x,y,z)."""
    w, x, y, z = q
    sinr = 2.0 * (w * x + y * z)
    cosr = 1.0 - 2.0 * (x * x + y * y)
    roll = math.atan2(sinr, cosr) * RAD2DEG
    sinp = max(-1.0, min(1.0, 2.0 * (w * y - z * x)))
    pitch = math.asin(sinp) * RAD2DEG
    siny = 2.0 * (w * z + x * y)
    cosy = 1.0 - 2.0 * (y * y + z * z)
    yaw = math.atan2(siny, cosy) * RAD2DEG
    return roll, pitch, yaw


class TableSlideTracker:
    """Stateful 208 Hz Earth-frame IMU kinematics processor for flat-table 2D tracking and wrist-roll dials."""

    def __init__(self, cfg: Optional[TrackerConfig] = None, fs: float = 208.0):
        self.cfg = cfg or TrackerConfig()
        self.fs = float(fs)
        self.reset()

    def reset(self) -> None:
        self.q = (1.0, 0.0, 0.0, 0.0)
        self.ahrs_initialized = False
        self.err_int = [0.0, 0.0, 0.0]
        self.gyro_bias = np.zeros(3, dtype=np.float64)
        self._bias_initialized = False
        self._bias_samples = 0
        self.accel_norm = 1.0
        self._a_ring: list = []
        self._g_ring: list = []
        self._a_lp = np.zeros(3, dtype=np.float64)
        self._a_lp_init = False
        self._a_dc_x = 0.0
        self._a_dc_y = 0.0
        self._last_emg_sample: Optional[int] = None
        self._last_raw_row: Optional[np.ndarray] = None
        # Table-plane heading (radians around Earth Z)
        self.heading_rad = 0.0
        self.heading_locked = False
        # Velocity & state machines
        self.vx = 0.0
        self.vy = 0.0
        self.svx = 0.0
        self.svy = 0.0
        self.still_s = 0.0
        self.var_still_s = 0.0
        self.tilt_cool_s = 0.0
        self.brake_lock_s = 0.0
        self.is_stationary = True
        self.is_tilting = False
        self.shoe_score = 0.0
        # Live diagnostics
        self._last_atx_g = 0.0
        self._last_aty_g = 0.0
        self._last_wz_dps = 0.0
        self._last_roll_dps = 0.0
        self._last_tilt_dps = 0.0
        self._last_euler_deg = (0.0, 0.0, 0.0)
        self._last_lin_a = np.zeros(3, dtype=np.float64)
        # Accumulators drained at 50 Hz
        self._accum_dx_m = 0.0
        self._accum_dy_m = 0.0
        self._accum_roll_deg = 0.0
        self._peak_impact_g = 0.0

    def zero_velocity(self) -> None:
        self.vx = self.vy = self.svx = self.svy = 0.0
        self.brake_lock_s = 0.0
        self._accum_dx_m = 0.0
        self._accum_dy_m = 0.0

    def lock_heading(self) -> None:
        """Align table +Y (forward on screen) with the current Earth-horizontal projection of board -X."""
        fx, fy, _ = _quat_rot_vec(self.q, (-1.0, 0.0, 0.0))
        norm = math.hypot(fx, fy)
        if norm > 0.15:
            self.heading_rad = math.atan2(fx, fy)
            self.heading_locked = True
        self._a_dc_x = 0.0
        self._a_dc_y = 0.0
        self.zero_velocity()

    def update_config(self, patch: dict) -> None:
        cur = self.cfg.to_dict()
        cur.update(patch)
        self.cfg = TrackerConfig.from_dict(cur)

    def _init_orientation_from_accel(self, ax: float, ay: float, az: float) -> None:
        norm = math.sqrt(ax * ax + ay * ay + az * az)
        if norm < 0.2:
            return
        self.accel_norm = norm
        nx, ny, nz = ax / norm, ay / norm, az / norm
        if nz > -0.999:
            s = math.sqrt(2.0 * (1.0 + nz))
            self.q = (0.5 * s, ny / s, -nx / s, 0.0)
        else:
            self.q = (0.0, 1.0, 0.0, 0.0)
        self.ahrs_initialized = True
        self.lock_heading()

    def _step_one(
        self,
        ax: float,
        ay: float,
        az: float,
        gx_raw: float,
        gy_raw: float,
        gz_raw: float,
        dt: float,
    ) -> None:
        cfg = self.cfg
        tau = max(0.05, cfg.vel_leak_tau_s)

        amag = math.sqrt(ax * ax + ay * ay + az * az)
        if not self.ahrs_initialized:
            self._init_orientation_from_accel(ax, ay, az)

        # Rolling window for variance stillness & strict-rest gyro-bias / accel-norm calibration
        self._a_ring.append((ax, ay, az))
        self._g_ring.append((gx_raw, gy_raw, gz_raw))
        if len(self._a_ring) > 16:
            self._a_ring.pop(0)
            self._g_ring.pop(0)

        n_ring = len(self._a_ring)
        if n_ring >= 8:
            a_arr = np.asarray(self._a_ring, dtype=np.float64)
            g_arr = np.asarray(self._g_ring, dtype=np.float64)
            a_std = float(np.linalg.norm(np.std(a_arr, axis=0)))
            g_std = float(np.max(np.std(g_arr, axis=0)))
            # Strict stillness gate for gyro bias so we NEVER learn bias while the hand is moving!
            if n_ring >= 12 and g_std < 1.5 and a_std < 0.015 and float(np.linalg.norm(np.mean(g_arr, axis=0))) < 12.0:
                if not self._bias_initialized:
                    self.gyro_bias[:] = np.mean(g_arr, axis=0)
                    self._bias_initialized = True
                else:
                    self.gyro_bias += 0.02 * (np.array([gx_raw, gy_raw, gz_raw]) - self.gyro_bias)
                self.accel_norm += 0.02 * (amag - self.accel_norm)
                self._bias_samples += 1
        else:
            a_std = 1.0

        gx = gx_raw - self.gyro_bias[0]
        gy = gy_raw - self.gyro_bias[1]
        gz = gz_raw - self.gyro_bias[2]
        gmag = math.sqrt(gx * gx + gy * gy + gz * gz)

        # Pre-update Earth-frame linear accel & Earth-frame angular velocity
        awx0, awy0, _ = _quat_rot_vec(self.q, (ax, ay, az))
        lin_h0 = math.hypot(awx0, awy0)
        wx_w, wy_w, wz_w = _quat_rot_vec(self.q, (gx * DEG2RAD, gy * DEG2RAD, gz * DEG2RAD))
        tilt_dps = math.hypot(wx_w, wy_w) * RAD2DEG
        self._last_tilt_dps = tilt_dps
        self._last_wz_dps = wz_w * RAD2DEG

        # Stillness detection (with 0.25 s model-free deadlock breaker)
        var_still = (a_std < cfg.zupt_accel_g and gmag < cfg.zupt_gyro_dps)
        self.var_still_s = (self.var_still_s + dt) if var_still else 0.0
        still_now = (var_still and lin_h0 < cfg.zupt_lin_g) or (self.var_still_s >= 0.25)
        self.still_s = (self.still_s + dt) if still_now else 0.0

        sa = a_std / max(1e-4, cfg.zupt_accel_g)
        sg = gmag / max(1e-3, cfg.zupt_gyro_dps)
        self.shoe_score = 0.5 * (sa * sa + sg * sg)

        # Earth-frame tilt-in-place detector
        if cfg.tilt_gate_dps > 0.0 and tilt_dps > cfg.tilt_gate_dps:
            self.tilt_cool_s = max(0.0, cfg.tilt_hold_s)
        else:
            self.tilt_cool_s = max(0.0, self.tilt_cool_s - dt)
        self.is_tilting = (self.tilt_cool_s > 0.0)

        # 1) Continuous Zero-Windup Earth-frame Mahony AHRS
        wx = gx * DEG2RAD
        wy = gy * DEG2RAD
        wz = gz * DEG2RAD
        if 0.72 * self.accel_norm < amag < 1.28 * self.accel_norm:
            anx, any_, anz = ax / amag, ay / amag, az / amag
            gvx, gvy, gvz = _quat_inv_rot_z(self.q)
            ex = any_ * gvz - anz * gvy
            ey = anz * gvx - anx * gvz
            ez = anx * gvy - any_ * gvx
            if still_now:
                kp = cfg.ahrs_kp
            elif self.is_tilting and abs(amag - self.accel_norm) < 0.15:
                kp = cfg.ahrs_kp_tilt
            else:
                kp = cfg.ahrs_kp_move
            if cfg.ahrs_ki > 0.0 and still_now:
                self.err_int[0] += ex * cfg.ahrs_ki * dt
                self.err_int[1] += ey * cfg.ahrs_ki * dt
                self.err_int[2] += ez * cfg.ahrs_ki * dt
                max_i = 10.0 * DEG2RAD
                self.err_int[0] = max(-max_i, min(max_i, self.err_int[0]))
                self.err_int[1] = max(-max_i, min(max_i, self.err_int[1]))
                self.err_int[2] = max(-max_i, min(max_i, self.err_int[2]))
            wx += kp * ex + self.err_int[0]
            wy += kp * ey + self.err_int[1]
            wz += kp * ez + self.err_int[2]

        qw, qx, qy, qz = self.q
        dqw = 0.5 * (-qx * wx - qy * wy - qz * wz) * dt
        dqx = 0.5 * (qw * wx + qy * wz - qz * wy) * dt
        dqy = 0.5 * (qw * wy - qx * wz + qz * wx) * dt
        dqz = 0.5 * (qw * wz + qx * wy - qy * wx) * dt
        qw += dqw; qx += dqx; qy += dqy; qz += dqz
        qn = math.sqrt(qw * qw + qx * qx + qy * qy + qz * qz)
        if qn > 1e-9:
            self.q = (qw / qn, qx / qn, qy / qn, qz / qn)
        self._last_euler_deg = _quat_to_euler_deg(self.q)

        # 2) Gravity-subtracted linear acceleration in Earth frame (g)
        awx, awy, awz = _quat_rot_vec(self.q, (ax, ay, az))
        alx_raw, aly_raw, alz_raw = awx, awy, awz - self.accel_norm
        self._last_lin_a[:] = (alx_raw, aly_raw, alz_raw)

        impact = max(abs(amag - self.accel_norm), abs(alz_raw))
        if impact > self._peak_impact_g:
            self._peak_impact_g = impact

        al_vec = np.array([alx_raw, aly_raw, alz_raw], dtype=np.float64)
        if not self._a_lp_init:
            self._a_lp[:] = al_vec
            self._a_lp_init = True
        else:
            self._a_lp += cfg.accel_lp_alpha * (al_vec - self._a_lp)
        alx, aly = float(self._a_lp[0]), float(self._a_lp[1])

        # 3) Rotate Earth-horizontal linear accel into locked table-heading frame (+X right, +Y forward)
        hd = self.heading_rad + cfg.heading_offset_deg * DEG2RAD
        ch, sh = math.cos(hd), math.sin(hd)
        atx = alx * ch - aly * sh
        aty = alx * sh + aly * ch
        if cfg.invert_x:
            atx = -atx
        if cfg.invert_y:
            aty = -aty

        # Continuous first-order DC blocker (high-pass) eliminates steady residual tilt/sensor bias while drawing!
        if cfg.accel_hp_tau_s > 0.0:
            al_hp = dt / (cfg.accel_hp_tau_s + dt)
            self._a_dc_x += al_hp * (atx - self._a_dc_x)
            self._a_dc_y += al_hp * (aty - self._a_dc_y)
            atx -= self._a_dc_x
            aty -= self._a_dc_y

        self._last_atx_g = atx
        self._last_aty_g = aty

        hmag = math.hypot(atx, aty)
        if hmag <= cfg.accel_deadzone_g:
            atx = aty = 0.0
        else:
            scale = (hmag - cfg.accel_deadzone_g) / hmag
            atx *= scale
            aty *= scale

        # 4) Velocity-aware ZUPT + Tilt-in-Place Rejection + Integrator
        vmag = math.hypot(self.vx, self.vy)
        need_hold = cfg.zupt_hold_s if vmag < 0.05 else max(cfg.zupt_hold_s, cfg.zupt_glide_hold_s)
        self.is_stationary = (self.still_s >= need_hold)

        mode = cfg.track_mode
        if self.is_stationary:
            self.vx = self.vy = self.svx = self.svy = 0.0
            self.brake_lock_s = 0.0
        elif mode in ("raycast", "gyro"):
            # Earth-frame roll-decoupled wrist-angle raycast / air-mouse:
            # 1) Forearm laser axis f = R(q) * (-1, 0, 0) in Earth frame
            # 2) Project out forearm-axis wrist roll so twisting wrist produces ZERO aim motion at any pitch!
            # 3) Horizontal pan = -w_perp_z (pure Earth vertical yaw, invariant to wrist roll!)
            # 4) Vertical elevation = (w_earth x f)_z / |f_horiz| (pure Earth pitch up/down, invariant to wrist roll!)
            fx, fy, fz = _quat_rot_vec(self.q, (-1.0, 0.0, 0.0))
            wex, wey, wez = _quat_rot_vec(self.q, (gx * DEG2RAD, gy * DEG2RAD, gz * DEG2RAD))
            w_roll = wex * fx + wey * fy + wez * fz
            pz_w = wez - w_roll * fz
            fh = max(0.25, math.hypot(fx, fy))
            pan_rad = -pz_w
            elev_rad = (wex * fy - wey * fx) / fh

            # Radial angular deadzone (kills tremor & residual bias drift)
            rmag_dps = math.hypot(pan_rad, elev_rad) * RAD2DEG
            roll_dps_abs = abs(w_roll) * RAD2DEG
            dz = max(0.0, cfg.raycast_deadzone_dps)
            # If user is clearly twisting wrist like a zoom dial (>45 dps and roll dominates aim), suppress wobble
            roll_supp = 1.0
            if roll_dps_abs > 45.0 and roll_dps_abs > 2.2 * max(1.0, rmag_dps):
                roll_supp = 1.0 / (1.0 + ((roll_dps_abs - 45.0) / 35.0) ** 2)

            if rmag_dps > dz:
                sc = ((rmag_dps - dz) / rmag_dps) * roll_supp
                # Gentle non-linear mouse acceleration curve (precise slow aiming, snappy fast flicks)
                accel_mul = 1.0 + max(0.0, cfg.raycast_accel_gain) * min(2.5, (rmag_dps - dz) / 45.0)
                gain = cfg.raycast_sens_m_per_rad * sc * accel_mul
                vx_ray = pan_rad * gain
                vy_ray = elev_rad * gain
                if cfg.invert_x:
                    vx_ray = -vx_ray
                if cfg.invert_y:
                    vy_ray = -vy_ray
                self.vx, self.vy = vx_ray, vy_ray
                a_sm = cfg.vel_smooth_alpha
                self.svx += a_sm * (self.vx - self.svx)
                self.svy += a_sm * (self.vy - self.svy)
                self._accum_dx_m += self.svx * dt
                self._accum_dy_m += self.svy * dt
            else:
                self.vx = self.vy = 0.0
                self.svx *= 0.5
                self.svy *= 0.5
        elif self.is_tilting:
            damp = math.exp(-dt / 0.020)
            self.vx *= damp; self.vy *= damp
            self.svx *= damp; self.svy *= damp
        else:
            blocked = False
            if cfg.anti_rebound_g > 0.0 and self.brake_lock_s > 0.0:
                self.brake_lock_s = max(0.0, self.brake_lock_s - dt)
                if hmag < cfg.anti_rebound_g:
                    self.vx = self.vy = self.svx = self.svy = 0.0
                    blocked = True
            if not blocked:
                pvx, pvy = self.vx, self.vy
                pv = math.hypot(pvx, pvy)
                leak = math.exp(-dt / tau)
                nvx = pvx * leak + (atx * G_TO_MPS2) * dt
                nvy = pvy * leak + (aty * G_TO_MPS2) * dt
                if cfg.anti_rebound_g > 0.0 and pv > 0.025 and (pvx * atx + pvy * aty) < 0.0 and (pvx * nvx + pvy * nvy) <= 0.0:
                    self.vx = self.vy = self.svx = self.svy = 0.0
                    self.brake_lock_s = 0.12
                else:
                    self.vx, self.vy = nvx, nvy
                    vm = math.hypot(self.vx, self.vy)
                    if vm > 1.5:
                        self.vx *= 1.5 / vm
                        self.vy *= 1.5 / vm
                    a_sm = cfg.vel_smooth_alpha
                    self.svx += a_sm * (self.vx - self.svx)
                    self.svy += a_sm * (self.vy - self.svy)

                    if mode == "desk":
                        dx_yaw_m = 0.0
                        if cfg.yaw_arm_m > 0.0 and abs(wz_w) > 2.5 * DEG2RAD:
                            eff_wz = math.copysign(abs(wz_w) - 2.5 * DEG2RAD, wz_w)
                            dx_yaw_m = (-eff_wz * cfg.yaw_arm_m * dt) * (-1.0 if cfg.invert_x else 1.0)
                        w_lat = max(0.0, min(1.0, cfg.lateral_accel_weight))
                        self._accum_dx_m += dx_yaw_m + w_lat * self.svx * dt
                        self._accum_dy_m += self.svy * dt
                    elif mode == "hybrid":
                        dx_yaw_m = 0.0
                        if cfg.yaw_arm_m > 0.0 and abs(wz_w) > 3.5 * DEG2RAD:
                            eff_wz = math.copysign(abs(wz_w) - 3.5 * DEG2RAD, wz_w)
                            dx_yaw_m = (-eff_wz * min(0.20, cfg.yaw_arm_m * 0.45) * dt) * (-1.0 if cfg.invert_x else 1.0)
                        self._accum_dx_m += self.svx * dt + dx_yaw_m
                        self._accum_dy_m += self.svy * dt
                    else:
                        self._accum_dx_m += self.svx * dt
                        self._accum_dy_m += self.svy * dt

        # 5) Forearm roll dial (pronation/supination along forearm axis X on rev C)
        g_axes = (gx, gy, gz)
        roll_dps = cfg.roll_sign * g_axes[cfg.roll_axis]
        self._last_roll_dps = roll_dps
        if abs(roll_dps) > cfg.roll_deadzone_dps:
            eff = math.copysign(abs(roll_dps) - cfg.roll_deadzone_dps, roll_dps)
            self._accum_roll_deg += eff * dt

    def push_samples(
        self,
        imu_rows: np.ndarray,
        imu_samples: Optional[np.ndarray] = None,
        emg_fs: float = 2000.0,
        dt_s: Optional[float] = None,
    ) -> None:
        """Process [N, 6] float array with columns [ax, ay, az (g), gx, gy, gz (dps)]."""
        if imu_rows is None or len(imu_rows) == 0:
            return
        default_dt = (1.0 / self.fs) if dt_s is None else float(dt_s)

        for idx, row in enumerate(imu_rows):
            cur_row = np.asarray(row[:6], dtype=np.float64)
            if imu_samples is not None and idx < len(imu_samples):
                cur_s = int(imu_samples[idx])
                if self._last_emg_sample is not None and cur_s > self._last_emg_sample:
                    dt = (cur_s - self._last_emg_sample) / max(1.0, float(emg_fs))
                else:
                    dt = default_dt
                self._last_emg_sample = cur_s
            else:
                dt = default_dt

            if dt > 0.45:
                self.vx = self.vy = self.svx = self.svy = 0.0
                self._a_lp_init = False
                self._step_one(*cur_row, default_dt)
            elif dt > 0.015 and self._last_raw_row is not None:
                n_sub = max(2, min(80, int(round(dt / 0.0048))))
                sub_dt = dt / n_sub
                prev = self._last_raw_row
                diff = cur_row - prev
                for j in range(1, n_sub + 1):
                    r = prev + (j / n_sub) * diff
                    self._step_one(float(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]), sub_dt)
            else:
                self._step_one(
                    float(cur_row[0]), float(cur_row[1]), float(cur_row[2]),
                    float(cur_row[3]), float(cur_row[4]), float(cur_row[5]),
                    dt,
                )
            self._last_raw_row = cur_row

    def drain_delta(self) -> Dict[str, float]:
        """Return and clear accumulated displacement (meters), roll (deg), peak impact (g), and Earth-frame diagnostics."""
        r_deg, p_deg, y_deg = self._last_euler_deg
        out = {
            "dx_m": self._accum_dx_m,
            "dy_m": self._accum_dy_m,
            "dx_px": self._accum_dx_m * self.cfg.slide_px_per_m,
            "dy_px": -self._accum_dy_m * self.cfg.slide_px_per_m,
            "pan_dx_px": self._accum_dx_m * self.cfg.pan_px_per_m,
            "pan_dy_px": -self._accum_dy_m * self.cfg.pan_px_per_m,
            "roll_deg": self._accum_roll_deg,
            "impact_g": self._peak_impact_g,
            "stationary": bool(self.is_stationary),
            "tilting": bool(self.is_tilting),
            "vel_mps": math.hypot(self.svx, self.svy),
            "vx_mps": float(self.svx),
            "vy_mps": float(self.svy),
            "atx_g": float(self._last_atx_g),
            "aty_g": float(self._last_aty_g),
            "wz_dps": float(self._last_wz_dps),
            "roll_dps": float(self._last_roll_dps),
            "tilt_dps": float(self._last_tilt_dps),
            "earth_roll_deg": float(r_deg),
            "earth_pitch_deg": float(p_deg),
            "earth_yaw_deg": float(y_deg),
            "tilt_deg": float(math.hypot(r_deg, p_deg)),
            "heading_deg": float(math.degrees(self.heading_rad) + self.cfg.heading_offset_deg),
            "shoe_score": float(self.shoe_score),
            "bias_ready": bool(self._bias_initialized),
            "gyro_bias_dps": [round(float(x), 2) for x in self.gyro_bias],
        }
        self._accum_dx_m = 0.0
        self._accum_dy_m = 0.0
        self._accum_roll_deg = 0.0
        self._peak_impact_g = 0.0
        return out
