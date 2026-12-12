"""EPS stall guard (T2F Accord, angle mode, EPS firmware V11/V12): back the effort off when the EPS's anti-stall protection
starts arming, before the arm burst ends in an EPS reset.

Evidence (V12 drives 2026-12-10/11, routes 54-5e, scripts in the 2026-12-12 c4-lowspeed-71 report): every one of the 10 EPS
resets while steering came after the anti-stall arm bit (0x6A5 B7 bit 3, sent in every V12 telemetry mode and in V11's frame)
had been on for 30-90 % of the last 0.5-1 s, with the effort (target - wheel) held at 2-9 deg, the wheel stalled (|rate|
< 20 deg/s) and the wheel at a large angle for the speed (35 deg at 13-15 m/s, 115-320 deg at 3-6 m/s). The arm bit is the one
precursor all 9 share (the 0x6A2 integrator wound up before only 3 of them). Arm duty with the effort under 4 deg is ~1 %, at
the 8 deg dwell ceiling with a stalled wheel 15-29 %: less effort is less motor current, and the arm clears.

Rule, per 100 Hz control frame while the sender steers:
  - accumulator: +dt on a frame whose latest 0x6A5 frames showed arm, -DECAY x dt otherwise, floored at 0, capped at ACC_MAX
  - it fires when the accumulator reaches FIRE_S: the effort ceiling walks from the effort at that moment down to
    GUARD_EFFORT_DEG over RAMP_S
  - it holds there until HOLD_S after the accumulator last rose (a new arm frame keeps it held)
  - then the ceiling rises at RELEASE_DEG_S until it reaches RELEASE_DONE_DEG, where the guard lets go
  - not steering (STANDBY), no arm information (stale 0x6A5, or a 0x6A5 layout whose byte 7 is a rolling counter): reset,
    no ceiling
Only ever shrinks |effort|, never its sign (sent = wheel + sign(e) x min(|e|, ceiling)), before the sender's per-frame step
limit, so the sent angle still moves at most one EPS jump / panda jerk step per frame. No panda or EPS limit is touched.

Flag files (read once a second, starpilot/car/honda/modified_eps.py): GUARD_FLAG "0" = off, absent or anything else = on;
FIRE_S_FLAG a number of seconds = the fire threshold (clamped to [0.02, 0.5]), absent / invalid = FIRE_S.
"""
import math

from opendbc.car import DT_CTRL

GUARD_FLAG = "/data/HondaEpsStallGuard"
FIRE_S_FLAG = "/data/HondaEpsStallGuardFireS"   # tune: FIRE_S in seconds, clamped to [FIRE_S_MIN, FIRE_S_MAX]

FIRE_S = 0.08            # arm time (leaky) before the guard fires; replay: fires 0.50-1.04 s before each of the 10 logged resets
FIRE_S_MIN, FIRE_S_MAX = 0.02, 0.5
DECAY = 0.5              # the accumulator decays at half the rate it fills
ACC_MAX = 0.5
GUARD_EFFORT_DEG = 3.0   # arm duty ~1 % below 4 deg of effort (stalled wheel, |wheel| >= 30 deg)
RAMP_S = 0.15            # effort walk down to GUARD_EFFORT_DEG
HOLD_S = 0.8             # after the last arm rise
RELEASE_DEG_S = 20.0     # ceiling rise after the hold
RELEASE_DONE_DEG = 60.0  # the guard lets go here (larger than any effort the dwell rule leaves)
LOG_EVERY_S = 0.5


class StallGuard:
  def __init__(self):
    self.acc_s = 0.0
    self.active = False
    self.releasing = False
    self.since_rise_s = 0.0
    self.ramp_from = math.inf
    self.ramp_s = 0.0
    self.ceiling = math.inf
    self.limited = False
    self.fires = 0               # per drive (never reset by reset())
    self.logs: list[str] = []

  def reset(self) -> None:
    fires, logs = self.fires, self.logs
    if self.active:
      logs.append("EPS stall guard off: not steering")
    self.__init__()
    self.fires, self.logs = fires, logs

  def step(self, arm: bool | None, steering: bool, effort_deg: float, v_ego: float = 0.0, wheel_deg: float = 0.0,
           dt: float = DT_CTRL, fire_s: float = FIRE_S) -> float:
    """One control frame. arm: the latest 0x6A5 arm state (None = unknown); steering: the sender steers this frame;
    effort_deg: this frame's requested effort (target - wheel) before the ceiling. Returns the ceiling (deg, inf = none)."""
    if not steering or arm is None:
      if self.active or self.acc_s > 0.0:
        self.reset()
      return math.inf
    if arm:
      self.acc_s = min(ACC_MAX, self.acc_s + dt)
      self.since_rise_s = 0.0
    else:
      self.acc_s = max(0.0, self.acc_s - DECAY * dt)
      self.since_rise_s += dt
    if not self.active:
      if self.acc_s < fire_s:
        self.ceiling = math.inf
        return self.ceiling
      self.active = True
      self.fires += 1
      self._start_down(abs(float(effort_deg)))
      self.logs.append(f"EPS stall guard on #{self.fires}: arm acc {self.acc_s:.2f} s, effort {effort_deg:.1f} deg, "
                       f"wheel {wheel_deg:.1f} deg, v_ego {v_ego:.1f} m/s")
    elif self.releasing and self.since_rise_s == 0.0:
      # armed again during the release: walk down again from where the release got to
      self._start_down(min(self.ceiling, abs(float(effort_deg))))
    if not self.releasing:
      self.ramp_s += dt
      x = min(1.0, self.ramp_s / RAMP_S)
      self.ceiling = self.ramp_from + (GUARD_EFFORT_DEG - self.ramp_from) * x
      if self.since_rise_s >= HOLD_S:
        self.releasing = True
    else:
      self.ceiling += RELEASE_DEG_S * dt
      if self.ceiling >= RELEASE_DONE_DEG:
        self.logs.append(f"EPS stall guard off: released, wheel {wheel_deg:.1f} deg, v_ego {v_ego:.1f} m/s")
        self.active = self.releasing = False
        self.acc_s = 0.0
        self.ceiling = math.inf
    return self.ceiling

  def _start_down(self, from_deg: float) -> None:
    self.releasing = False
    self.ramp_from = max(float(from_deg), GUARD_EFFORT_DEG)
    self.ramp_s = 0.0

  def apply(self, target_deg: float, wheel_deg: float, ceiling: float) -> float:
    """The target with its effort bounded by the ceiling; |effort| only shrinks, sign kept."""
    e = float(target_deg) - float(wheel_deg)
    self.limited = abs(e) > ceiling
    if not self.limited:
      return float(target_deg)
    return float(wheel_deg) + math.copysign(ceiling, e)


def parse_seconds(text: str | None, default: float, lo: float, hi: float) -> float:
  """A tune file's content: a finite number -> clamped to [lo, hi]; absent / anything else -> default."""
  try:
    v = float((text or "").strip())
  except ValueError:
    return default
  return min(max(v, lo), hi) if math.isfinite(v) else default


def arm_bit(b7: int) -> bool:
  """0x6A5 B7 bit 3: the anti-stall arm flag (V11 and V12 layouts alike)."""
  return bool(int(b7) & 0x08)
