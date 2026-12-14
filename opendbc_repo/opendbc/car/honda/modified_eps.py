"""Angle-capable (modified) EPS Honda helpers: the 0x6A4 interlock cars (HondaFlags.EPS_MODIFIED) and angle mode.

This branch steers an angle-capable EPS in angle mode only (EPS build 0x15, honda_meps_angle_mode.py). The torque-mode modified-EPS
steering stage (ModifiedEpsSteering), its override / fade / torque-scale / assist settings and the torque PTM tunes are gone:
Angle Mode off, or no angle build announced, steers as a stock EPS (stock tune, stock maps, stock threshold). The EPS owns the
driver-override law in angle mode, so the press detector below only reports.

Kept free of openpilot settings: openpilot attaches a source of ModifiedEpsSettings (starpilot/car/honda/modified_eps.py)
to the car controller; without one the defaults below apply.
"""
from dataclasses import dataclass

import numpy as np

from opendbc.car import DT_CTRL
from opendbc.car.common.conversions import Conversions as CV
from opendbc.car.honda.meps.boost import (DEFAULT_B_MAX_ANGLE as BOOST_DEFAULT_B_MAX_ANGLE, DEFAULT_MAX_ANGLE as BOOST_DEFAULT_MAX_ANGLE,
                                           DEFAULT_MAX_SPEED as BOOST_DEFAULT_MAX_SPEED)
from opendbc.car.honda.meps.cmd_lowpass import DEFAULT_HZ as CMD_LOWPASS_DEFAULT_HZ
from opendbc.car.honda.meps.dwell_limit import STALL_RATE_DEG_S as DWELL_STALL_RATE
from opendbc.car.honda.meps.stall_guard import FIRE_S as GUARD_FIRE_S
from opendbc.car.honda.meps.torque_mult import DEFAULT_MIN_SPEED as MULT_DEFAULT_MIN_SPEED
from opendbc.car.honda.values import HondaFlags, STEER_THRESHOLD

STOCK_STEER_THRESHOLD = 1200
# angle mode's press detector (it only reports: the EPS owns the override law), stock-1200 units, fixed values
ANGLE_OVERRIDE_START_TORQUE = 1560   # a press starts above this
ANGLE_OVERRIDE_END_TORQUE = 624      # and ends once torque stays under this for RELEASE_HOLD_S
# Steering Angle Rate Limit ceiling (HondaEpsAngleRateLimit, deg/s): the Clarity EPS's own reference slew limit is about 170
# deg/s, so a higher cap changes nothing; a saved value above it is clamped when read (starpilot/car/honda/modified_eps.py)
ANGLE_RATE_LIMIT_MAX_DEG_S = 170.0


@dataclass(frozen=True)
class ModifiedEpsSettings:
  min_steer_speed_mph: int = 1           # HondaMinSteerSpeed, no steering below this (0 = no speed gate)
  angle_rate_limit_deg_s: float = 170.0  # HondaEpsAngleRateLimit, angle mode: cap on the target's rate in CarController (0 = off)
  dwell_limit: bool = True               # /data/HondaEpsDwellLimit ("0" = off): T2F Accord effort dwell limit (meps/dwell_limit.py)
  dwell_stall_aware: bool = True         # /data/HondaEpsDwellStallAware ("0" = off): its stall-aware rule below 9 m/s
  dwell_stall_rate: float = DWELL_STALL_RATE  # /data/HondaEpsDwellStallRate (deg/s): the wheel rate that counts as following
  stall_guard: bool = True               # /data/HondaEpsStallGuard ("0" = off): T2F Accord anti-stall arm guard (meps/stall_guard.py)
  stall_guard_fire_s: float = GUARD_FIRE_S   # /data/HondaEpsStallGuardFireS (s): arm time before it fires
  fast_engage: bool = True               # /data/HondaEpsFastEngage ("0" = off): faster engage above 9-15 m/s (honda_meps_angle_mode)
  torque_mult_code: int | None = None    # /data/HondaEpsTorqueMult (0-7): T2F Accord EPS torque multiplier (meps/torque_mult.py); None = file absent
  mult_lat_scale: float | None = 1.0     # /data/HondaEpsMultLatScale: effort trim above 1x, [0.1, 1]; None = invalid file (holds 1x)
  mult_min_speed: float = MULT_DEFAULT_MIN_SPEED  # /data/HondaEpsMultMinSpeed (m/s): codes above 1x only above this speed; 0 = no gate
  cmd_lowpass: bool = True               # /data/HondaEpsCmdLowpass ("0" = off): T2F Accord steering command low-pass (meps/cmd_lowpass.py)
  cmd_lowpass_hz: float = CMD_LOWPASS_DEFAULT_HZ            # /data/HondaEpsCmdLowpassHz: its cutoff, [1, 10] Hz
  boost_lever: int = 0                   # /data/HondaEpsBoost (0-3): EPS V13 boost lever (meps/boost.py); 0 = off (default)
  boost_max_speed: float = BOOST_DEFAULT_MAX_SPEED  # /data/HondaEpsBoostMaxSpeed (m/s): boost only at or below this speed
  boost_max_angle: float = BOOST_DEFAULT_MAX_ANGLE  # /data/HondaEpsBoostMaxAngle (deg): Lever A only at or below this |angle|
  boost_b_armed: bool = False            # /data/HondaEpsBoostLeverBArmed ("1"): Lever B allowed; else levers 2 / 3 run as A
  boost_b_max_angle: float = BOOST_DEFAULT_B_MAX_ANGLE  # /data/HondaEpsBoostLeverBMaxAngle (deg): Lever B's angle limit
  tele_mode: int = 0                     # EPS V12-V15 0x6A5 telemetry mode for this drive (meps/telemetry.py), 0-11 (8, 9: V13; 10, 11: V15)
  tele_source: str = "default"           # "fixed" (/data/HondaEpsTeleMode), "cycle" (/data/HondaEpsTeleCycle) or "default"
  tele_next: int | None = None           # cycle only: the mode the next drive will use
  stuck_backoff: bool = True             # /data/HondaEpsStuckBackoff ("0" = off): T2F Accord V15 stuck-wheel back-off (meps/v15.py)
  arm_drop: bool = True                  # /data/HondaEpsArmDrop ("0" = off): T2F Accord V15 arm-chatter request drop (meps/v15.py)
  zero_speed: bool = False               # /data/HondaEpsZeroSpeed ("1" = on): T2F Accord steers down to 0 (no Min Steer Speed
                                         # gate, no 3 mph HUD gate); OFF until a 0-speed EPS build is confirmed on the car


DEFAULT_SETTINGS = ModifiedEpsSettings()


def modified_eps(CP) -> bool:
  return (CP.brand == "honda" and bool(CP.flags & HondaFlags.EPS_MODIFIED) and
          not CP.passive and not CP.dashcamOnly and not CP.notCar)


def current_settings(source) -> ModifiedEpsSettings:
  return source.current() if source is not None else DEFAULT_SETTINGS


def steering_pressed_threshold(CP, torque: int) -> float:
  # The levels are in stock-1200 units; a car whose stock threshold differs scales them (0 = the car's stock threshold).
  stock = STEER_THRESHOLD.get(CP.carFingerprint, STOCK_STEER_THRESHOLD)
  if torque <= 0:
    return stock
  return torque if stock == STOCK_STEER_THRESHOLD else stock * torque / STOCK_STEER_THRESHOLD


# Angle mode (the EPS owns the override law; CarState runs this detector on the fixed ANGLE_OVERRIDE_* levels): both levels
# rise in sharp turns, by ANGLE_THRESHOLD_SCALE (the levels are the straight-road values, up to 5 deg).
# Owner's 0x05 angle-mode drive 11-19 (route 000000ea, 15 segments, lateral active,
# no press within 2 s): |torque| max 1193 / p99.9 991 at 0-5 deg, 591 at 5-15, 1218 at 15-45, but 1601 (p99.9 1585, 21
# frames > 1300) at 45-90 deg; real presses peaked 1500-2700. A false press in a sharp turn would yield the angle loop
# mid-turn, so from 45 deg the levels are 1.28 x (start 1560 -> 2000, the old single setting's
# value). These factors keep the old behaviour exactly: the single 2000 setting scaled 0.78 / 0.84 / 1.0 at 5 / 15 / 45
# deg.
ANGLE_THRESHOLD_BP = [5., 15., 45.]       # |steering angle| deg
ANGLE_THRESHOLD_SCALE = [1.0, 1.08, 1.28]


def angle_mode_threshold(threshold: float, steering_angle_deg: float) -> float:
  return threshold * float(np.interp(abs(steering_angle_deg), ANGLE_THRESHOLD_BP, ANGLE_THRESHOLD_SCALE))


def lane_change_nudge_torque(CP) -> float | None:
  # With steeringPressed raised on a modified EPS, a lane-change nudge still counts at the car's stock threshold.
  return STEER_THRESHOLD.get(CP.carFingerprint, STOCK_STEER_THRESHOLD) if modified_eps(CP) else None


# A press starts once |torque| exceeds the start level and ends once it has stayed under the end level for
# RELEASE_HOLD_S. With one level the press flickered: the cut takes away the torque the driver leans on, their reading
# drops under the line, the fade brings it back and they cross again (2026-11 logs, 7 cars: 58-79% of presses within
# 1.5 s of the last). The hold is 0.1 s: 0.3 s kept openpilot off ~0.3 s after the driver let go (Clarity 11-15: 0.29 s,
# then the 0.5 s fade), and on the CR-V A220's recorded torque 0.1 s cut the re-presses within 1.5 s as far as 0.15 s did.
# 11-24 (owner): the end level went from 0.6 to 0.4 of the start (drivers still steering through a turn let their torque
# sag below 60 % and openpilot took back over mid-manoeuvre). 11-26: two levels (start 1560, end 624). An end level at or above the start is taken as the start.
RELEASE_HOLD_S = 0.1


class SteeringPressedHysteresis:
  def __init__(self):
    self.pressed = False
    self.below_s = 0.0

  def update(self, steering_torque: float, start: float, end: float) -> bool:
    if not self.pressed:
      self.pressed = abs(steering_torque) > start
      self.below_s = 0.0
    else:
      self.below_s = self.below_s + DT_CTRL if abs(steering_torque) < min(end, start) else 0.0
      self.pressed = self.below_s < RELEASE_HOLD_S - 1e-6
    return self.pressed


def below_min_steer_speed(v_ego: float, min_steer_speed_mph: float) -> bool:
  """The Min Steer Speed gate. 0 turns it off: at standstill vEgo dithers around zero (-1e-5 .. 0), so `v < 0` would
  drop the request on every negative sample (Clarity joystick 11-24: request on/off every 0.3 s at a stop)."""
  return min_steer_speed_mph > 0 and v_ego < min_steer_speed_mph * CV.MPH_TO_MS
