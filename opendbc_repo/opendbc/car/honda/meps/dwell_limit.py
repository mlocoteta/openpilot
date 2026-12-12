"""Dwell-limited, angle-scheduled effort ceiling (Stage 1 of the reset-lockout experiment). T2F Accord, build 0x15 only.

Hypothesis: the build 0x15 EPS resets because openpilot holds a high command at a large wheel angle long enough (~0.9 s
of motor-output chatter) for the EPS's stock anti-stall protection to fire. Bound the dwell of that condition, not the
command itself, so cornering authority stays.

What "command" means here. In angle mode the 0xE4 STEER_TORQUE field (bytes 0-1) is not a torque: it is the angle
target, raw = -10 x deg (honda_meps_angle_mode.AngleModeSender -> CarController -> hondacan, byte 2 = 0x4C DRIVE). Route
0000003f: the field tracks the wheel (r = 0.96, median |target - wheel| 1.0 deg), so the spec's "|STEER_TORQUE| >= 500"
band and its "|angle| 45-90 deg" band are the same frames. What the EPS turns into motor current is the loop error, target
minus wheel (its loop output 0x6A4 ANGLE_OUT runs ~570 counts/deg and saturates at 32767 before the resets). moff duty on
that route, engaged, |wheel| >= 20 deg: 0.0% for |target - wheel| < 8 deg, 2.8% at 8-12, 17.6% at 12-20 deg. Before each of
the three resets the target ran 14-55 deg ahead of the wheel with the loop output at or near saturation.

So the ceiling applies to the EFFORT e = target - wheel, in degrees. Capping the target itself (the literal port of a
torque ceiling) would steer the wheel back out of a turn.

  - only ever reduces |e|; never raises it and never changes its sign: sent = wheel + sign(e) * min(|e|, ceiling)
  - trigger region: |wheel| >= TRIGGER_ANGLE_DEG and |requested e| >= TRIGGER_EFFORT_DEG (the requested effort, so
    limiting cannot release its own trigger)
  - accumulator: +dt per frame in the region; out of the region for RELEASE_S it decays at 1 s/s
  - ceiling: none below DWELL_FREE_S; from DWELL_FREE_S to DWELL_FULL_S it tapers linearly from the effort requested when
    the taper began down to CEILING_DEG; CEILING_DEG from DWELL_FULL_S on, until the accumulator decays below DWELL_FREE_S
  - the sender's per-frame step limit (EPS jump threshold, panda's jerk step) still applies after this, so the sent angle
    never jumps; the sender's own trajectory keeps following the plan, and the target walks back to it when the ceiling lifts

Stall-aware below STALL_AWARE_MAX_V (2026-12-12, V12 drives 53-5e; flag file STALL_AWARE_FLAG "0" = off): at a crawl the
cap above was the low-speed angle shortfall. Hands-off, the wheel turns ~3 deg/s per degree of effort (8 deg -> ~23 deg/s), so
once the ceiling held the effort at 8 deg the wheel crawled at 10-25 deg/s while the plan ran 50-270 deg ahead (|sent - wheel|
p50 7.7-8.0 deg at 0-6 m/s on every route). The resets it was meant to stop still came, all 9 driven ones with the effort
held at that 8 deg and the wheel stalled (|rate| < 10 deg/s) at a large angle. So below STALL_AWARE_MAX_V a frame only counts
toward the dwell while the wheel is stalled: turning toward the target at >= STALL_RATE_DEG_S it counts as out of the region
and the accumulator decays at once (no RELEASE_S wait). A wheel that follows keeps full effort; a wheel that stalls is capped
as before (and the arm guard, meps/stall_guard.py, backs the effort off if the EPS's anti-stall arms anyway).

Every number is a starting point from one route (3 resets, 51 moff frames). CarController logs the accumulator and ceiling
(carlog lines at each limiting episode's start, every LOG_EVERY_S while it lasts, and its end); the rlog's raw CAN
(0x6A2 wheel, the sent 0xE4) and carControl's plan also let tools/lateral/eps_reset_watch.py recompute them offline.
"""
import math

from opendbc.car import DT_CTRL

TRIGGER_EFFORT_DEG = 10.0  # |target - wheel|: moff 0% below 8 deg, 2.8% at 8-12, 17.6% at 12-20 (route 3f, |wheel| >= 20)
TRIGGER_ANGLE_DEG = 20.0   # |wheel|: moff 0.0% below 20 deg in every band
DWELL_FREE_S = 0.30        # full authority for this long in the region
DWELL_FULL_S = 0.60        # the ceiling is reached by this dwell
CEILING_DEG = 8.0          # tapered-to effort: the top of the band with 0% moff
RELEASE_S = 0.25           # out of the region this long before the accumulator decays
LOG_EVERY_S = 0.25
STALL_AWARE_MAX_V = 9.0    # m/s: stall-aware below this (the 0-9 m/s shortfall band; above it the dwell rule is unchanged)
STALL_RATE_DEG_S = 12.0    # turning toward the target at least this fast = following (capped-wheel median 16-24 deg/s,
                           # pre-reset stalls 0-10 deg/s)

# Flag file read by openpilot's settings source (starpilot/car/honda/modified_eps.py) once a second: "0" turns the limiter
# off without a reinstall or reboot; absent or anything else = on. A file, not a Params key, so the experiment needs no
# rebuild of the prebuilt libparams.
DWELL_LIMIT_FLAG = "/data/HondaEpsDwellLimit"
# "0" = the dwell counts every frame in the region at every speed again (the 12-10 rule); absent or anything else = stall-aware
STALL_AWARE_FLAG = "/data/HondaEpsDwellStallAware"
# tune: STALL_RATE_DEG_S in deg/s, clamped to [STALL_RATE_MIN, STALL_RATE_MAX]; absent / invalid = the default
STALL_RATE_FLAG = "/data/HondaEpsDwellStallRate"
STALL_RATE_MIN, STALL_RATE_MAX = 3.0, 60.0


def dwell_limit_car(CP) -> bool:
  """The car the thresholds come from: the 9th-gen Accord with the declared T2F build 0x15 EPS (angle mode)."""
  from opendbc.car.honda.honda_meps_angle_mode import DECLARED_EPS_CARS, angle_mode
  from opendbc.car.honda.values import HondaFlags
  return bool(angle_mode(CP) and CP.carFingerprint in DECLARED_EPS_CARS and CP.flags & HondaFlags.EPS_DECLARED)


class DwellLimiter:
  def __init__(self):
    self.acc_s = 0.0             # dwell accumulator
    self.out_s = 0.0             # time out of the region
    self.taper_from = math.inf   # requested |effort| when the taper began
    self.ceiling = math.inf      # the ceiling applied this frame (inf = none)
    self.in_region = False
    self.following = False       # stall-aware: in the region but the wheel follows (does not count)
    self.limited = False         # this frame's effort was reduced

  def reset(self) -> None:
    self.__init__()

  def step(self, requested_effort_deg: float, wheel_deg: float, dt: float = DT_CTRL, wheel_rate_deg_s: float | None = None,
           v_ego: float | None = None, stall_aware: bool = False, stall_rate: float = STALL_RATE_DEG_S) -> float:
    """Advance one frame; returns the ceiling (deg, inf = none) for this frame. stall_aware (with the wheel rate and speed):
    below STALL_AWARE_MAX_V a wheel turning toward the target at >= STALL_RATE_DEG_S does not count toward the dwell."""
    e = abs(float(requested_effort_deg))
    self.in_region = abs(float(wheel_deg)) >= TRIGGER_ANGLE_DEG and e >= TRIGGER_EFFORT_DEG
    self.following = bool(self.in_region and stall_aware and wheel_rate_deg_s is not None and v_ego is not None and
                          float(v_ego) < STALL_AWARE_MAX_V and
                          math.copysign(1.0, float(requested_effort_deg)) * float(wheel_rate_deg_s) >= stall_rate)
    if self.in_region and not self.following:
      self.acc_s += dt
      self.out_s = 0.0
    elif self.following:
      self.out_s = 0.0
      self.acc_s = max(0.0, self.acc_s - dt)
    else:
      self.out_s += dt
      if self.out_s >= RELEASE_S:
        self.acc_s = max(0.0, self.acc_s - dt)
    if self.acc_s < DWELL_FREE_S:
      self.taper_from = math.inf
      self.ceiling = math.inf
      return self.ceiling
    if not math.isfinite(self.taper_from):
      self.taper_from = max(e, CEILING_DEG)
    x = min(1.0, (self.acc_s - DWELL_FREE_S) / (DWELL_FULL_S - DWELL_FREE_S))
    self.ceiling = self.taper_from + (CEILING_DEG - self.taper_from) * x
    return self.ceiling

  def apply(self, target_deg: float, wheel_deg: float, dt: float = DT_CTRL, wheel_rate_deg_s: float | None = None,
            v_ego: float | None = None, stall_aware: bool = False, stall_rate: float = STALL_RATE_DEG_S) -> float:
    """The target with its effort (target - wheel) bounded by this frame's ceiling. |effort| only shrinks; sign kept."""
    e = float(target_deg) - float(wheel_deg)
    ceiling = self.step(e, wheel_deg, dt, wheel_rate_deg_s, v_ego, stall_aware, stall_rate)
    self.limited = abs(e) > ceiling
    if not self.limited:
      return float(target_deg)
    return float(wheel_deg) + math.copysign(ceiling, e)
