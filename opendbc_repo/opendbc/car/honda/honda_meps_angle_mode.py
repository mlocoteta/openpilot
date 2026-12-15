"""Angle mode: openpilot sends a steering-wheel angle target in 0xE4 to an angle-mode EPS build, protocol v3 only, build 0x15
(meps/protocol.py, rwd-xray lab/PROTOCOL_V3_20261125.md). Every other build (v1 0x04-0x0A, v2 0x0B-0x0D, the prototypes
0x0E-0x14, a build this openpilot does not know yet) is unsupported: eps_cal_status faults it ("unsupported_build" /
"unknown_build") and nothing steers. The EPS owns the whole driver-override law, so openpilot never sends YIELD.

Chosen at startup by the setting ANGLE_MODE_PARAM (Night Star / Galaxy row "Angle Mode", default on): card's startup
hook (openpilot starpilot/car/honda/honda_meps_angle_mode.py) calls apply_angle_mode, which on a car with an angle-mode EPS
image sets HondaFlags.MEPS_ANGLE_MODE and steerControlType = angle. Off: the angle image runs its stock torque mode
with the stock tune (torque frames; the v3 front end reads any non-angle frame as stock mode). On a Clarity whose EPS is
not a v3 build, the 0x6A4 interlock never reports ready, so openpilot faults and sends no steering.

0xE4 in angle mode (every frame, 100 Hz; CarController, hondacan._create_steering_control_v3):
  steering: byte 2 = 0x4C DRIVE (bits 3:2 = 3 with the request bit 0 mark an angle frame; never the 0x0C YIELD frame),
           bytes 0-1 the target, byte 3 0. Only while the EPS reports in 0x6A4 that it runs MODE 1 (eps_cal_status.angle_ready) and
           lateral is active.
  otherwise: STANDBY, byte 2 = 0x0D with target 0, so the EPS selects its angle table set at LKAS idle.
Panda (safety bit HondaSafetyFlags.MEPS_ANGLE, honda.h): the marker only as STANDBY while lateral is not allowed; the
  request bit never in angle mode. Steering: the standard angle rule of the other angle brands, |target| <= the
  3.6 m/s^2 angle (std_angle_limit) and per-frame step <= the 3.6 m/s^3 jerk step (std_angle_step), at speed - 1 m/s,
  with the last target reset to the measured angle after a blocked frame or while not steering. No exemptions: the
  sender applies the same limits to every frame.
Units: bytes 0-1 = the EPS's own angle raw value (0.1 deg/bit, raw = -10 * CS.steeringAngleDeg; rack-linear on a
  linear-angle EPS).

Limits (all inside the EPS's own, so its jump-reject fault and its clamps never act in normal driving):
  - per-frame step <= 0.6 x the EPS jump threshold (4 deg/10 ms below 5 m/s, 1 deg/10 ms from 15 m/s; the EPS
    allows 0.8 x at the worst frame spacing) and <= 0.9 x the EPS reference slew (5 m/s^3 lateral jerk, 170 deg/s cap)
  - the target moves as a rate- and acceleration-limited trajectory: rate <= TARGET_RATE(v), acceleration <=
    TARGET_ACCEL(v) (~1.5 x the wheel acceleration openpilot produced hands-off in torque mode, p99), braking ahead of
    the target so it never overshoots
  - the Steering Angle Rate Limit setting (HondaEpsAngleRateLimit, deg/s, 0 = off; CarController passes it) lowers the
    rate cap further
  - engage: the trajectory starts at the measured angle and wheel rate, its limits ramp
    from ENGAGE_FLOOR to full and the effort fade eases the loop in over ENGAGE_FADE_S (no override setting shapes it)
  - |desired| <= panda's 3.6 m/s^2 angle; the sent angle never moves more than panda's 3.6 m/s^3 jerk step per frame
  - T2F Accord build 0x15 only: a dwell-limited ceiling on the effort (target - wheel) after a long dwell at a large wheel
    angle (meps/dwell_limit.py, flag file /data/HondaEpsDwellLimit "0" = off), before the per-frame step limit
    Below 9 m/s it is stall-aware (dwell_limit.STALL_AWARE_FLAG): a wheel still turning toward the target does not count
  - T2F Accord build 0x15 only: the stall guard (meps/stall_guard.py, flag file /data/HondaEpsStallGuard "0" = off) walks the
    effort down to 3 deg once the EPS's anti-stall arm flag (0x6A5 B7 bit 3) has been on ~0.1 s, holds it, then releases
  - T2F Accord V15 only: angle_cap_guard.AngleCapGuard (Mat's live-tunable effort cap, stall-unwind guard on the 0x6A2
    integrator, arm-burst backoff on the 0x6A5 arm bit; settings /data/t2f_tune.json). Runs every frame. While the file is in
    force its effort limit replaces the dwell limit and the stall guard above (the stuck back-off and the arm drop still
    apply); without the file the frame is today's and the module only reports
  - T2F Accord, EPS torque multiplier above 1x only (meps/torque_mult.py): the effort (target - wheel) scaled by the
    operator's trim (lat_scale in [0.1, 1]), after the dwell limit and before the per-frame step limit
  - override: nothing changes, the target stays the plan and the EPS lets go of the wheel by itself
  - not active: the target is the measured angle (the Tesla pattern), so the first target the EPS sees equals its own
    angle.
"""
import numpy as np

from opendbc.car import DT_CTRL, scale_tire_stiffness
from opendbc.car import structs
from opendbc.car.lateral import ISO_LATERAL_ACCEL
from opendbc.car.honda.meps.dwell_limit import STALL_RATE_DEG_S, DwellLimiter
from opendbc.car.honda.meps.stall_guard import FIRE_S as GUARD_FIRE_S, StallGuard
from opendbc.car.honda.meps.torque_mult import scale_effort
from opendbc.car.honda.angle_profiles import AngleProfile, angle_profile, own_geometry, safety_param_bits, vm_angle_limit
from opendbc.car.honda.values import CAR, HondaFlags, HondaSafetyFlags, is_angle_image

ANGLE_MODE_PARAM = "HondaMepsAngleMode"   # BOOL, default "1" (params_keys.h); read once at startup
RAW_PER_DEG = -10.0           # 0x14A STEER_ANGLE factor is -0.1

# EPS limits (angle_ref.py v3: JUMP, SLEW, AMAX), speed m/s
_V = [0., 5., 8., 10., 12., 15., 20., 25., 30.]
EPS_JUMP_DEG = [4.0, 4.0, 3.1, 2.5, 1.9, 1.0, 1.0, 1.0, 1.0]                     # per 10 ms
EPS_SLEW_DEG_S = [170.0, 170.0, 170.0, 143.9, 103.1, 69.7, 43.8, 31.8, 25.3]
ANGLE_STEP_DEG = [min(0.6 * j, 0.9 * s * DT_CTRL) for j, s in zip(EPS_JUMP_DEG, EPS_SLEW_DEG_S, strict=True)]
AMAX_V = [5., 8., 10., 12., 16., 20., 25., 30.]
EPS_AMAX_DEG = [379., 160., 109., 80.3, 50.0, 35.3, 25.7, 20.4]
ANGLE_MAX_FRAC = 0.95
# panda's limits (honda.h honda_angle_accel_limit), the standard angle rule of the other angle brands: 3.6 m/s^2 lateral
# accel and 3.6 m/s^3 lateral jerk (opendbc car/lateral.py MAX_LATERAL_ACCEL / MAX_LATERAL_JERK), with the angle for a
# lateral acceleration from the EPS's own clamp table (0.9 x EPS_AMAX_DEG = 3.6 m/s^2), 1/v^2 below 5 and above 30 m/s,
# capped at STEER_ANGLE_MAX. Panda evaluates them at speed - 1 m/s, openpilot at v_ego, so openpilot stays inside.
STD_ACCEL_SCALE = 0.9
STEER_ANGLE_MAX = 500.0       # deg (panda HONDA_ANGLE_MAX); the logged wheel reached 439
# Linear-angle EPS (build 0x0C on): the same 3.6 m/s^2 limit in the EPS's rack-linear units (0x6A2), i.e. the published
# limit above converted through the firmware VGR map, at the EPS clamp table's knots. Generated with panda's copy
# (honda.h honda_angle_accel_limit_linear) by rwd-xray lab/clarity/CLARITY_ANGLE_MODE_0x0C_20261122/gen_linear_limit.py;
# the EPS clamp is never tighter. 1/v^2 above 80 m/s.
# understeer (cautious second car, owner's car), same method (rwd-xray shared notes CLARITY_ARAGON_UNDERSTEER.md)
LINEAR_SPREAD_KUS = (0.00049, 0.00062)
LINEAR_LIMIT_V = [1.0, 4.13, 4.25, 4.5, 4.75, 5., 8., 10., 12., 16., 20., 25., 30., 32.5, 35., 37.5, 40., 45., 50., 60., 80.]
LINEAR_LIMIT_DEG = [578.36, 578.30, 546.10, 486.34, 434.20, 390.11, 156.61, 102.65, 73.63, 44.91, 31.47, 22.85, 18.15,
                    15.45, 13.35, 11.64, 10.22, 8.05, 6.52, 4.53, 2.56]
STEER_ANGLE_MAX_LINEAR = 578.4   # deg (panda HONDA_ANGLE_MAX_LINEAR)
# target trajectory (v2): rate and acceleration limits by speed, engage fade
_VT = [0., 5., 10., 15., 20., 30.]
TARGET_RATE_DEG_S = [150., 150., 100., 60., 40., 25.]
TARGET_ACCEL_DEG_S2 = [450., 600., 450., 300., 225., 180.]    # 1.5 x torque-mode hands-off p99 (11-15 route)
ENGAGE_S, ENGAGE_FLOOR = 1.5, 0.15    # limits ramp 15% -> 100% after the request rises; ENGAGE_S = default engage time
ENGAGE_FADE_S = 1.25                  # the engage fade CarController uses (the EPS owns the override law: no override setting shapes it)
# Fast engage at speed (T2F Accord, 2026-12-12 highway review: a re-engage after an override mid-curve at 20-27 m/s left the
# sent angle 8-14 deg short of the plan for ~1 s, 1-2.5 m of lane drift). Above FAST_ENGAGE_V1 the limit ramp runs over
# FAST_ENGAGE_RAMP_S from FAST_ENGAGE_FLOOR and the effort fade over FAST_ENGAGE_FADE_S; below FAST_ENGAGE_V0 everything is as
# before (the reset risk lives at low speed); in between a smoothstep blend by v_ego. The per-frame step (EPS jump / panda jerk
# step) still bounds every frame. Flag file FAST_ENGAGE_FLAG "0" = off.
FAST_ENGAGE_FLAG = "/data/HondaEpsFastEngage"
FAST_ENGAGE_V0, FAST_ENGAGE_V1 = 9.0, 15.0
FAST_ENGAGE_RAMP_S, FAST_ENGAGE_FADE_S, FAST_ENGAGE_FLOOR = 0.5, 0.4, 0.5
RAW_MAX = 32767


def angle_build(CP) -> bool:
  """An EPS image that can run angle mode: the Clarity (profile 0) and every car with an angle profile
  (angle_profiles.py), only on an angle PTM image, which reports '+' in both separator slots (39990+TJB+A220,
  39990+TRW+A020); a torque PTM image (39990-TJB,A220) keeps torque mode whatever the setting says."""
  if not CP.flags & HondaFlags.EPS_MODIFIED:
    return False
  return (CP.carFingerprint == CAR.HONDA_CLARITY or angle_profile(CP) is not None) and angle_image(CP)


def angle_image(CP) -> bool:
  return bool(CP.flags & HondaFlags.EPS_DECLARED) or any(fw.ecu == "eps" and is_angle_image(fw.fwVersion) for fw in CP.carFw)


# EPS that cannot be queried over CAN: the angle image is declared by the owner (DECLARED_EPS_PARAM, default off) instead of
# read from the firmware version. The 9th-gen Accord's T2F EPS talks to the car only through the LKAS serial line (rwd-xray
# lab/t2f-angle, image 39990+T2F+L310, build 0x15). Declaring it on a stock EPS steers nothing: the stock EPS never sends
# 0x6A4, so eps_cal_status never reports the angle build ready and openpilot sends no angle target (and, with angle mode
# chosen, no torque either; turning the declaration off restores the stock torque path).
DECLARED_EPS_PARAM = "HondaAccordT2FAngleEps"
DECLARED_EPS_CARS = frozenset((CAR.HONDA_ACCORD_9G,))


def declare_angle_eps(CP, declared: bool):
  """Startup, before apply_angle_mode: a declared angle EPS on a car whose EPS cannot be queried counts as an angle image."""
  if declared and CP.carFingerprint in DECLARED_EPS_CARS:
    CP.flags |= HondaFlags.EPS_MODIFIED.value | HondaFlags.EPS_DECLARED.value
  return CP


ACCORD_9G_ANGLE_TIRE_STIFFNESS_FACTOR = 0.83


def apply_angle_mode(CP, requested: bool):
  """Startup choice. Only a Clarity on modified EPS firmware, or a car with an angle profile on its angle PTM image, can
  run the angle build; every other car is untouched."""
  if angle_image(CP) and not (requested and angle_build(CP)):
    # an angle image with angle mode off runs its STOCK torque mode (v2 MODE 0): stock tune (interface.py), and no
    # modified-EPS behaviour anywhere (steer maps, PTM calibration, thresholds, controller)
    CP.flags &= ~(HondaFlags.EPS_MODIFIED.value | HondaFlags.EPS_DECLARED.value)
  if requested and angle_build(CP):
    CP.flags |= HondaFlags.MEPS_ANGLE_MODE.value
    CP.steerControlType = structs.CarParams.SteerControlType.angle
    # panda's angle rule (honda.h HONDA_PARAM_ANGLE), the standard angle rule: request/payload/target only while lateral
    # is allowed, |target| within the 3.6 m/s^2 angle, per-frame steps within the 3.6 m/s^3 jerk step, the first target
    # within one step of the wheel
    CP.safetyConfigs[-1].safetyParam |= HondaSafetyFlags.MEPS_ANGLE.value
    profile = angle_profile(CP)
    if profile is not None:
      # a profile car (linear from the start, 0x6A2 the RX check): panda's vehicle-model row, in param bits 15:13. The
      # EPS publishes wheel degrees at the on-center ratio, so the vehicle model starts paramsd at that ratio (the
      # CarSpecs ratio of a VGR rack is not it: the RDX's 11.95 against 16.2 learned).
      CP.safetyConfigs[-1].safetyParam |= safety_param_bits(profile)
      CP.steerRatio = own_geometry(CP).steer_ratio  # the platform's own ratio (rows may be shared)
    # as the other angle cars (torque_data/override.toml): maxLateralAccel is the angle-mode limit the UI torque bar's
    # lateral-acceleration estimate is scaled to. The torque-mode value (0.32, the Accord's measured max via substitute.toml)
    # pegs the bar at a tenth of what openpilot can command; controls clip lateral accel at ISO_LATERAL_ACCEL (3.0, no roll).
    # Nothing else reads it in angle mode (the torque controller is not used, controls use their own limit).
    CP.maxLateralAccel = ISO_LATERAL_ACCEL
    # every angle build steers down to standstill (the proof gates' parking cases); an angle image keeps the stock tune
    # (interface.py), which may carry a stock minimum steer speed, so angle mode sets these itself
    CP.steerAtStandstill = True
    CP.minSteerSpeed = -1.0
    if CP.carFingerprint == CAR.HONDA_ACCORD_9G:
      # 2026-12-12 highway review (angle drives, routes 53-5e): yaw / wheel-angle curvature in steady curves ran 0.94-0.95 at
      # 17-30 m/s against the VM's 1.0, i.e. ~6% more understeer than tsf 1.0 predicts; 0.83 gives that slope. paramsd's
      # stiffness learner barely moves (reset to 1.0 every drive), so this is what the VM uses. Angle mode only on
      # accord-combined: the TI / SSV3 tunes keep the 1.0 they were fit on.
      CP.tireStiffnessFactor = ACCORD_9G_ANGLE_TIRE_STIFFNESS_FACTOR
      CP.tireStiffnessFront, CP.tireStiffnessRear = scale_tire_stiffness(CP.mass, CP.wheelbase, CP.centerToFront,
                                                                         ACCORD_9G_ANGLE_TIRE_STIFFNESS_FACTOR)
  return CP


def angle_mode(CP) -> bool:
  return bool(CP.flags & HondaFlags.MEPS_ANGLE_MODE)


def std_angle_limit(v_ego: float, linear: bool = False, profile: AngleProfile | None = None) -> float:
  """The 3.6 m/s^2 steering-wheel angle (deg), panda's absolute limit at this speed (linear: in rack-linear units; a
  profile: panda's vehicle-model row for that car, angle_profiles.vm_angle_limit)."""
  v = max(float(v_ego), 1.0)
  if profile is not None:
    return vm_angle_limit(v, profile)
  if linear:
    lim = float(np.interp(v, LINEAR_LIMIT_V, LINEAR_LIMIT_DEG)) if v <= LINEAR_LIMIT_V[-1] else \
          LINEAR_LIMIT_DEG[-1] * (LINEAR_LIMIT_V[-1] / v) ** 2
    # panda's car-to-car spread scaling (honda.h honda_angle_accel_limit_linear): a second Clarity understeers less
    lim *= (1.0 + LINEAR_SPREAD_KUS[0] * v * v) / (1.0 + LINEAR_SPREAD_KUS[1] * v * v)
    return min(lim, STEER_ANGLE_MAX_LINEAR)
  if v < AMAX_V[0]:
    lim = STD_ACCEL_SCALE * EPS_AMAX_DEG[0] * (AMAX_V[0] / v) ** 2
  elif v > AMAX_V[-1]:
    lim = STD_ACCEL_SCALE * EPS_AMAX_DEG[-1] * (AMAX_V[-1] / v) ** 2
  else:
    lim = STD_ACCEL_SCALE * float(np.interp(v, AMAX_V, EPS_AMAX_DEG))
  return min(lim, STEER_ANGLE_MAX)


def std_angle_step(v_ego: float, linear: bool = False, profile: AngleProfile | None = None) -> float:
  """Per-frame step (deg) from the 3.6 m/s^3 jerk limit: jerk = accel = 3.6, so the 3.6 m/s^2 angle per second."""
  return std_angle_limit(v_ego, linear, profile) * DT_CTRL


def angle_limit(v_ego: float, linear: bool = False, profile: AngleProfile | None = None) -> float:
  # 0.95 x the EPS's 4.0 m/s^2 table (inside the 0x0B 3.6 clamp only below 5 m/s, where 1/v^2 takes over) and never past
  # panda's 3.6 m/s^2 angle
  if profile is not None:   # panda's row; each profile car's EPS clamp is never tighter (angle_profiles.py)
    return std_angle_limit(v_ego, True, profile)
  if linear:   # the 0.95 x 4.0 table only binds below 5 m/s, where the 1/v^2 panda limit is tighter anyway
    return std_angle_limit(v_ego, True)
  return min(ANGLE_MAX_FRAC * float(np.interp(v_ego, AMAX_V, EPS_AMAX_DEG)), std_angle_limit(v_ego))


def fast_engage_weight(v_ego: float) -> float:
  """0 below FAST_ENGAGE_V0, 1 above FAST_ENGAGE_V1, smoothstep in between."""
  x = min(1.0, max(0.0, (float(v_ego) - FAST_ENGAGE_V0) / (FAST_ENGAGE_V1 - FAST_ENGAGE_V0)))
  return x * x * (3.0 - 2.0 * x)


def engage_times(engage_s: float, v_ego: float, fast: bool) -> tuple[float, float, float]:
  """(limit ramp s, effort fade s, ramp floor) at this speed. fast off or below FAST_ENGAGE_V0: (engage_s, engage_s,
  ENGAGE_FLOOR), today's values. Never slower than engage_s."""
  w = fast_engage_weight(v_ego) if fast and engage_s > 0.0 else 0.0
  if w <= 0.0:
    return engage_s, engage_s, ENGAGE_FLOOR
  ramp = min(engage_s, engage_s + (FAST_ENGAGE_RAMP_S - engage_s) * w)
  fade = min(engage_s, engage_s + (FAST_ENGAGE_FADE_S - engage_s) * w)
  return ramp, fade, max(ENGAGE_FLOOR, ENGAGE_FLOOR + (FAST_ENGAGE_FLOOR - ENGAGE_FLOOR) * w)


def angle_to_raw(angle_deg: float) -> int:
  return int(max(-RAW_MAX, min(RAW_MAX, round(angle_deg * RAW_PER_DEG))))


class AngleModeSender:
  """Turns actuators.steeringAngleDeg into the 0xE4 angle target. update() returns (raw, steering).
  profile: a profile car's angle profile (angle_profiles.py): linear from the start, limits from panda's row for it."""
  def __init__(self, profile: AngleProfile | None = None, dwell_limiter: DwellLimiter | None = None,
               stall_guard: StallGuard | None = None):
    self.profile = profile
    # T2F Accord build 0x15 only (meps/dwell_limit.py): bounds the dwell of a large effort at a large wheel angle
    self.dwell = dwell_limiter
    # same car (meps/stall_guard.py): backs the effort off while the EPS's anti-stall protection arms
    self.guard = stall_guard
    self.apply_angle = 0.0
    self.apply_rate = 0.0
    self.active_frames = 0
    self.sent_active = False
    self.linear = profile is not None   # linear-angle EPS (0x0C on): desired / measured / limits are rack-linear (CarController sets it)
    self.out_angle = 0.0      # the angle actually sent (= apply_angle once the effort fade is done)
    # T2F Accord V15 fork side (meps/v15.StuckBackoff, CarController sets it): the outward effort ceiling at a stuck wheel
    self.stuck = None
    # T2F Accord V15 (angle_cap_guard.AngleCapGuard, CarController sets it): the live-tunable effort cap / stall-unwind guard /
    # arm-burst backoff. update() runs every frame. Only while /data/t2f_tune.json is in force (tune.loaded) does its output
    # replace the dwell limit and the stall guard; without the file it only reports (status) and the frame is today's.
    self.angle_guard = None
    self.acg_tuned = False    # this frame's effort came from AngleCapGuard
    self.acg_req_effort = 0.0  # this frame's requested effort (trajectory - wheel) before any effort limit
    # the stall guard's last frame, for CarController's cap log: requested effort, ceiling, limited
    self.guard_req_effort = 0.0
    self.guard_ceiling = float("inf")
    self.ramp_x = 0.0         # engage progress of the limit ramp and the effort fade (monotonic while steering)
    self.fade_x = 0.0
    self.chop_bound = False   # this frame's trajectory limit came from the chop ramp-in (chop_frac < the engage ramp)

  def update(self, lat_active: bool, desired_deg: float, measured_deg: float, v_ego: float,
             angle_ready: bool, measured_rate_deg_s: float = 0.0, engage_s: float = ENGAGE_S,
             rate_limit_deg_s: float = 0.0, effort_fade: bool = True, dwell_limit: bool = True,
             lat_scale: float = 1.0, stall_aware: bool = False, stall_guard: bool = False,
             arm: bool | None = None, stall_rate: float = STALL_RATE_DEG_S, guard_fire_s: float = GUARD_FIRE_S,
             fast_engage: bool = False, stuck_backoff: bool = False, acg_integ: int = 0,
             acg_arm: bool = False, chop_frac: float = 1.0) -> tuple[int, bool]:
    active = bool(lat_active and angle_ready)
    if active and not self.sent_active and abs(float(measured_deg)) > std_angle_limit(v_ego, self.linear, self.profile):
      # no engage while the wheel is beyond panda's 3.6 m/s^2 angle: the first target must be within one step of the
      # wheel and inside the limit, so panda would block every frame (the Hyundai EV9 path gates the request the same
      # way). CarController reports the dropped request to the loop-running interlock, so it does not count.
      active = False
    if self.dwell is not None and not (active and dwell_limit):
      self.dwell.reset()
    if self.guard is not None and not (active and stall_guard):
      self.guard.reset()
    if self.stuck is not None and not (active and stuck_backoff):
      self.stuck.reset()
    if not active:
      if self.angle_guard is not None:
        # every frame, steering or not, so its timers reset; the output is not used (STANDBY)
        self.angle_guard.update(float(desired_deg), float(measured_deg), float(measured_rate_deg_s), float(v_ego), False,
                                int(acg_integ), bool(acg_arm))
      self.acg_tuned, self.acg_req_effort = False, 0.0
      self.apply_angle, self.apply_rate = float(measured_deg), float(measured_rate_deg_s)
      self.out_angle = float(measured_deg)
      self.active_frames, self.sent_active = 0, False
      self.ramp_x = self.fade_x = 0.0
      self.chop_bound = False
      return 0, False
    lim = angle_limit(v_ego, self.linear, self.profile)
    # clamp the target, not the output, so the output still moves along the limited trajectory (from a measured angle
    # above the clamp it walks down to it instead of jumping, which the EPS would reject)
    target = float(np.clip(float(desired_deg), -lim, lim))
    ramp_s, fade_s, floor = engage_times(engage_s, v_ego, fast_engage)
    if engage_s > 0.0:
      # progress never goes back (a speed drop mid-engage slows it, it does not undo it)
      self.ramp_x = max(self.ramp_x, min(1.0, self.active_frames * DT_CTRL / ramp_s))
      self.fade_x = max(self.fade_x, min(1.0, (self.active_frames + 1) * DT_CTRL / fade_s))
    fade = 1.0 if engage_s <= 0.0 else min(1.0, floor + (1.0 - floor) * self.ramp_x)
    # step: 0.6 x the EPS jump threshold and panda's jerk step (the 3.6 m/s^3 standard)
    step = min(float(np.interp(v_ego, _V, ANGLE_STEP_DEG)), std_angle_step(v_ego, self.linear, self.profile))
    rate_cap = min(float(np.interp(v_ego, _VT, TARGET_RATE_DEG_S)), step / DT_CTRL)
    if rate_limit_deg_s > 0.0:                # Steering Angle Rate Limit (Night Star / Galaxy), 0 = off
      rate_cap = min(rate_cap, rate_limit_deg_s)
    # T2F Accord V15 chop recovery (meps/v15.ChopRecovery): after an arm-drop pause the trajectory limits are also at most
    # chop_frac of normal (1.0 = no limit); the tighter of it and the engage ramp binds
    self.chop_bound = chop_frac < fade
    fade = min(fade, float(chop_frac))
    rate_max = fade * rate_cap
    accel_max = fade * float(np.interp(v_ego, _VT, TARGET_ACCEL_DEG_S2))
    err = target - self.apply_angle
    # exact discrete braking curve: the fastest rate from which the trajectory can still stop at the target with
    # accel_max per frame (the continuous sqrt(2*A*e) overshoots by a frame)
    ad = accel_max * DT_CTRL
    brake = ad * (((0.25 + 2.0 * abs(err) / (ad * DT_CTRL)) ** 0.5) - 0.5) if ad > 0 else 0.0
    rate_des = float(np.sign(err)) * min(rate_max, brake, abs(err) / DT_CTRL)
    self.apply_rate += float(np.clip(rate_des - self.apply_rate, -accel_max * DT_CTRL, accel_max * DT_CTRL))
    # rate_max shapes rate_des only, so a wheel already turning faster at engage eases down at accel_max instead of being
    # stopped in one frame; the EPS's own per-frame jump limit stays a hard bound
    step_rate = step / DT_CTRL
    self.apply_rate = float(np.clip(self.apply_rate, -step_rate, step_rate))
    self.apply_angle += self.apply_rate * DT_CTRL
    # effort fade: the EPS loop pushes in proportion to (target - wheel), so sending wheel + w * (trajectory - wheel)
    # scales its effort by w. w eases 0 -> 1 (smoothstep) over engage_s after the request rises, so the loop takes the
    # wheel over gently instead of pulling it onto the trajectory at full stiffness. The sent angle still moves at most
    # the EPS's per-frame jump limit.
    out = self.apply_angle
    if effort_fade and engage_s > 0.0:
      x = self.fade_x
      w = x * x * (3.0 - 2.0 * x)
      out = float(measured_deg) + w * (self.apply_angle - float(measured_deg))
    self.acg_req_effort = out - float(measured_deg)
    self.acg_tuned = False
    if self.angle_guard is not None:
      # the effort cap of /data/t2f_tune.json (angle_cap_guard.py): target = this frame's trajectory (after the engage fade,
      # before any effort limit). Always run (status, timers); its output only counts while the file is in force.
      capped = self.angle_guard.update(out, float(measured_deg), float(measured_rate_deg_s), float(v_ego), True,
                                       int(acg_integ), bool(acg_arm))
      if self.angle_guard.tune.loaded:
        self.acg_tuned = True
        out = capped
        # the file's cap replaces the dwell ceiling (8 deg) and the stall guard's 3 deg hold, so neither re-clamps it
        if self.dwell is not None:
          self.dwell.reset()
        if self.guard is not None:
          if self.guard.active:
            self.guard.logs.append("EPS stall guard off: /data/t2f_tune.json owns the effort cap")
            self.guard.active = False
          self.guard.reset()
          self.guard_req_effort, self.guard_ceiling = self.acg_req_effort, float("inf")
    if self.dwell is not None and dwell_limit and not self.acg_tuned:
      # effort ceiling (target - wheel) after a long dwell at a large angle; only shrinks it, sign kept. Before the step walk
      # below, so the sent angle still moves at most one EPS jump / panda jerk step per frame.
      out = self.dwell.apply(out, float(measured_deg), wheel_rate_deg_s=float(measured_rate_deg_s), v_ego=float(v_ego),
                             stall_aware=stall_aware, stall_rate=stall_rate)
    if self.guard is not None and stall_guard and not self.acg_tuned:
      # after the dwell ceiling: the arm guard's ceiling (inf unless it fired), same rule, before the step walk below
      ceiling = self.guard.step(arm, True, out - float(measured_deg), float(v_ego), float(measured_deg), fire_s=guard_fire_s)
      self.guard_req_effort, self.guard_ceiling = out - float(measured_deg), ceiling
      out = self.guard.apply(out, float(measured_deg), ceiling)
    if self.stuck is not None and stuck_backoff:
      # T2F Accord V15 (meps/v15.StuckBackoff): a wheel stuck at a large angle at low speed gets its outward effort walked
      # down to 0 instead of held; only shrinks it, before the step walk below
      out = self.stuck.step(out, float(measured_deg), float(measured_rate_deg_s), float(v_ego))
    if lat_scale < 1.0:
      # EPS torque multiplier above 1x (meps/torque_mult.py): the EPS's current per degree of effort is raised by the firmware,
      # so the effort is scaled down by the operator's trim; only shrinks it, sign kept, before the step walk
      out = scale_effort(out, float(measured_deg), lat_scale)
    if not self.sent_active:
      self.out_angle = float(measured_deg)   # panda: the first target within one step of the measured angle
    std_lim = std_angle_limit(v_ego, self.linear, self.profile)
    self.out_angle = float(np.clip(self.out_angle + np.clip(out - self.out_angle, -step, step), -std_lim, std_lim))
    self.active_frames += 1
    self.sent_active = True
    return angle_to_raw(self.out_angle), True
