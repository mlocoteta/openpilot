"""EPS firmware V13-BOOST authority boost (T2F Accord, angle mode): the 0xE4 byte-3 0xC window and the openpilot-side gate.

Firmware side (analysis-2017accord notes/V13-BOOST-BUILD-SPEC.md, builds/build_v13_boost_t2f.py, flash-gate handoff
2026-12-12 section 0.FORK). Guard C = (byte 3 & 0xF0) == 0xC0, disjoint from the multiplier (& 0xF8 == 0xA0) and the
telemetry select (& 0xF0 == 0xB0):
  0xC0  boost OFF, clears the request (BOOST_REQ = 0)
  0xC1  Lever A: the hold limiter (gp+0x6b64) stops decaying on a held angle, so a held turn keeps ~1.9x of its authority
        (ceiling 1996 -> 3839, under the DTC-0x15 window); no peak raise
  0xC2  Lever B: the firmware drives the existing V11/V12 multiplier at code 3 (x2) itself, downstream of the DTC check,
        capped by the thermal rail. This is the lever behind the old x2 / x4 resets
  0xC3  both
Every 0xC frame refreshes BOOST_FRESH (~100 ticks at ~493 Hz, ~203 ms); a stale request counts as 0, so the stream must
keep going (this module sends it on every DRIVE frame, 10 ms apart; a telemetry burst takes 4 frames, 40 ms). The firmware
holds the hard interlock on every tick (no fault, loop running, enabled, armed, no driver override, |Vq| < 0x6000, fresh
request, a 12-tick debounce in, instant out). It does NOT gate on speed or angle: that is this module's job.

Mutual exclusion with the multiplier (meps/torque_mult.py). The firmware arbiter, while Lever B is requested but not in
effect, forces the multiplier code to 0 on every tick until a 0xC0 clears the request; and while the boost stream runs, the
multiplier's own FRESH runs out. So the two never share byte 3:
  - boost enters only while the multiplier sends no code (its own gate / ramp has released it, byte 3 0x00 = release)
  - from the frame the boost enters until its clear has gone out, the multiplier is held at code 0 (reason "boost") and
    its speed-gate ramp restarts, so it comes back through its 1x-continuous trim ramp
  - on gate-out: CLEAR_FRAMES DRIVE frames of 0xC0 (clears the request), then RELEASE_FRAMES of 0x00 (releases a x2 the
    Lever-B arbiter staged; it would otherwise linger for its ~200 ms FRESH), then the multiplier path again
A clear that cannot go out (the car disengaged: STANDBY frames carry 0x00 and the firmware drops the boost on its own) waits
for the next ready DRIVE frame; the multiplier stays held until it has.

The gate (openpilot side), every frame; the boost runs only while ALL hold:
  - /data/HondaEpsBoost = 1 / 2 / 3 (BOOST_FLAG; absent, 0 or anything else = off, the default)
  - lateral active on a DRIVE frame, SSV3 angle latch confirmed (meps/ssv3_latch.py)
  - no steerFaultTemporary / steerFaultPermanent, 0x6A2 REF_LATCHED == 1, no EPS reset in the last RESET_HOLDOFF_S
  - no driver press (carState steeringPressed)
  - vEgo <= max speed (BOOST_MAX_SPEED_FLAG, default DEFAULT_MAX_SPEED) and max(|wheel|, |planned target|) <= max angle
    (BOOST_MAX_ANGLE_FLAG, default DEFAULT_MAX_ANGLE)
Hysteresis: it enters only SPEED_HYST / ANGLE_HYST inside both limits, held ENTER_HOLD_S with every interlock clear and no
multiplier code; it leaves at once when any interlock fails or either limit is crossed, and then needs the full hold again.
Defaults (conservative, no mode-8 reset data yet): 8 m/s (the V12 low-speed shortfall band 0-8 m/s) and 30 deg (the
design's first cut; every V12 reset came above 40 deg, most above 110 deg). The files are clamped to MAX_SPEED_CAP /
MAX_ANGLE_CAP so a typo cannot open the reset corner.
"""
import math

from opendbc.car import DT_CTRL

BOOST_FLAG = "/data/HondaEpsBoost"                  # 0 off (default), 1 Lever A, 2 Lever B, 3 both
BOOST_MAX_SPEED_FLAG = "/data/HondaEpsBoostMaxSpeed"   # m/s; absent / invalid = DEFAULT_MAX_SPEED
BOOST_MAX_ANGLE_FLAG = "/data/HondaEpsBoostMaxAngle"   # deg; absent / invalid = DEFAULT_MAX_ANGLE

GUARD = 0xC0
GUARD_MASK = 0xF0
LEVER_NAMES = {0: "off", 1: "A (hold)", 2: "B (x2)", 3: "A+B"}

DEFAULT_MAX_SPEED = 8.0     # m/s
MAX_SPEED_CAP = 12.0
DEFAULT_MAX_ANGLE = 30.0    # deg, |wheel| and |planned target|
MAX_ANGLE_CAP = 45.0
SPEED_HYST = 0.5            # enter at <= limit - 0.5 m/s, leave at > limit
ANGLE_HYST = 5.0            # enter at <= limit - 5 deg, leave at > limit
ENTER_HOLD_S = 0.3
RESET_HOLDOFF_S = 10.0      # after an EPS reset (0x6A2 reset detector) no boost for this long
CLEAR_FRAMES = 3            # 0xC0 DRIVE frames on gate-out
RELEASE_FRAMES = 1          # then 0x00 DRIVE frames (release a staged x2)
STREAM_MAX_GAP_S = 0.15     # the firmware's FRESH lasts ~203 ms; the stream must never pause longer than this
LOG_EVERY_S = 1.0

IDLE, ON, CLEAR = "idle", "on", "clear"

# why the boost is not on (the first that applies)
OFF, NOT_STEERING, SSV3_UNLATCHED, STEER_FAULT, REF_UNLATCHED, EPS_RESET, OVERRIDE, SPEED, ANGLE, MULT_ACTIVE, HOLD = (
  "off", "lat_inactive", "ssv3_unlatched", "steer_fault", "ref_unlatched", "eps_reset", "override", "speed", "angle",
  "mult_active", "hold")


def parse_lever(text: str | None) -> int:
  """The flag file's content: "1".."3" -> that lever set; absent, "0" or anything else -> 0 (off)."""
  if text is None:
    return 0
  t = text.strip()
  return int(t) if len(t) == 1 and t in "0123" else 0


def _parse_limit(text: str | None, default: float, cap: float) -> float:
  if text is None:
    return default
  try:
    value = float(text.strip())
  except ValueError:
    return default
  if not math.isfinite(value) or value <= 0.0:
    return default
  return min(value, cap)


def parse_max_speed(text: str | None) -> float:
  """m/s: a finite number > 0 clamped to MAX_SPEED_CAP; absent / invalid / <= 0 -> DEFAULT_MAX_SPEED."""
  return _parse_limit(text, DEFAULT_MAX_SPEED, MAX_SPEED_CAP)


def parse_max_angle(text: str | None) -> float:
  """deg: a finite number > 0 clamped to MAX_ANGLE_CAP; absent / invalid / <= 0 -> DEFAULT_MAX_ANGLE."""
  return _parse_limit(text, DEFAULT_MAX_ANGLE, MAX_ANGLE_CAP)


def boost_byte3(lever: int) -> int:
  return GUARD | (int(lever) & 0x3)


def is_boost_byte(b3: int) -> bool:
  return (int(b3) & GUARD_MASK) == GUARD


class Boost:
  """Per frame: decide() before the multiplier's decide (its result holds the multiplier at code 0), commit() after the
  sender with whether the frame is DRIVE (gives byte 3 or passes the multiplier's through), note_sent() with the byte that
  actually went out (after a telemetry burst may have replaced it). Log lines are queued on `logs`."""
  def __init__(self):
    self.state = IDLE
    self.lever = 0              # the lever streamed while ON
    self.requested = 0          # the flag file's lever
    self.reason = OFF           # why not ON ('' while ON)
    self.in_s = 0.0             # time inside the entry corner with every interlock clear
    self.clear_left = 0
    self.release_left = 0
    self.since_c_s = 0.0        # since the last 0xC1-3 actually sent (while ON)
    self.max_gap_s = 0.0        # the longest pause in the stream while ON (diagnostic; must stay < STREAM_MAX_GAP_S)
    self.reset_count = None
    self.since_reset_s = 1e9
    self.on_s = 0.0             # total ON time this drive
    self.episode_s = 0.0
    self.episodes = 0
    self.log_s = 0.0
    self.max_speed = DEFAULT_MAX_SPEED
    self.max_angle = DEFAULT_MAX_ANGLE
    self.last_v = self.last_ang = 0.0
    self.logs: list[str] = []

  @property
  def owns(self) -> bool:
    """The boost owns byte 3 (ON, or its clear has not gone out yet): the multiplier must send no code."""
    return self.state != IDLE

  def _interlock(self, lat_active, ssv3_ready, steer_fault, ref_latched, pressed) -> str:
    if self.requested == 0:
      return OFF
    if not lat_active:
      return NOT_STEERING
    if not ssv3_ready:
      return SSV3_UNLATCHED
    if steer_fault:
      return STEER_FAULT
    if ref_latched is not True:
      return REF_UNLATCHED
    if self.since_reset_s < RESET_HOLDOFF_S - 1e-6:
      return EPS_RESET
    if pressed:
      return OVERRIDE
    return ""

  def decide(self, lever: int, lat_active: bool, steer_fault: bool, ref_latched: bool | None, pressed: bool,
             v_ego: float, wheel_deg: float, target_deg: float, ssv3_ready: bool = True, mult_code: int = 0,
             reset_count: int | None = None, max_speed: float = DEFAULT_MAX_SPEED,
             max_angle: float = DEFAULT_MAX_ANGLE) -> bool:
    """Returns `owns` for this frame (True = hold the multiplier at code 0)."""
    self.requested = int(lever) if lever in (1, 2, 3) else 0
    self.max_speed = min(max(float(max_speed), 0.0), MAX_SPEED_CAP)
    self.max_angle = min(max(float(max_angle), 0.0), MAX_ANGLE_CAP)
    self.since_reset_s += DT_CTRL
    if reset_count is not None:
      if self.reset_count is not None and reset_count != self.reset_count:
        self.since_reset_s = 0.0
      self.reset_count = reset_count

    v = abs(float(v_ego))
    ang = max(abs(float(wheel_deg)), abs(float(target_deg)))
    if not (math.isfinite(v) and math.isfinite(ang)):
      v, ang = math.inf, math.inf
    self.last_v, self.last_ang = v, ang
    reason = self._interlock(lat_active, ssv3_ready, steer_fault, ref_latched, pressed)
    if not reason and v > self.max_speed:
      reason = SPEED
    if not reason and ang > self.max_angle:
      reason = ANGLE

    if self.state == ON:
      if reason:
        self._leave(reason, v, ang)
      elif self.requested != self.lever:
        self.logs.append(f"EPS boost lever {self.lever} -> {self.requested} ({LEVER_NAMES[self.requested]})")
        self.lever = self.requested
    elif self.state == IDLE:
      if not reason:
        if v > self.max_speed - SPEED_HYST:
          reason = SPEED
        elif ang > self.max_angle - ANGLE_HYST:
          reason = ANGLE
        elif mult_code:
          reason = MULT_ACTIVE
      if reason:
        self.in_s = 0.0
      else:
        self.in_s += DT_CTRL
        if self.in_s >= ENTER_HOLD_S - 1e-6:
          self._enter(v, ang)
        else:
          reason = HOLD
    self.reason = "" if self.state == ON else (reason or self.reason)
    return self.owns

  def _enter(self, v, ang):
    self.state = ON
    self.lever = self.requested
    self.since_c_s = 0.0
    self.episode_s = 0.0
    self.episodes += 1
    self.log_s = 0.0
    self.logs.append(f"EPS boost on: lever {self.lever} ({LEVER_NAMES[self.lever]}), v {v:.2f} m/s, angle {ang:.1f} deg, "
                     f"limits {self.max_speed:g} m/s / {self.max_angle:g} deg")

  def _leave(self, reason, v, ang):
    self.state = CLEAR
    self.clear_left = CLEAR_FRAMES
    self.release_left = RELEASE_FRAMES
    self.in_s = 0.0
    self.logs.append(f"EPS boost off: reason {reason}, lever {self.lever}, {self.episode_s:.2f} s, v {v:.2f} m/s, "
                     f"angle {ang:.1f} deg, max stream gap {self.max_gap_s * 1000:.0f} ms, total {self.on_s:.2f} s")

  def commit(self, drive: bool, byte3: int, ssv3_ready: bool = True) -> int:
    """This frame's byte 3: the stream byte while ON on a DRIVE frame, the clear sequence on a ready DRIVE frame, else the
    multiplier's byte (code 0 while the boost owns it)."""
    if self.state == ON and not drive:
      self._leave(NOT_STEERING, self.last_v, self.last_ang)
    if not drive:
      return byte3
    if self.state == ON:
      return boost_byte3(self.lever)
    if self.state == CLEAR and ssv3_ready:
      return GUARD if self.clear_left > 0 else 0x00
    return byte3

  def note_sent(self, drive: bool, b3: int) -> None:
    """The byte 3 that actually went out (a telemetry burst may have replaced ours): counts the clear and the stream gap."""
    if self.state == ON:
      self.on_s += DT_CTRL
      self.episode_s += DT_CTRL
      self.log_s += DT_CTRL
      if drive and is_boost_byte(b3) and (b3 & 0x3):
        self.since_c_s = 0.0
      else:
        self.since_c_s += DT_CTRL
        self.max_gap_s = max(self.max_gap_s, self.since_c_s)
      if self.log_s >= LOG_EVERY_S - 1e-6:
        self.log_s = 0.0
        self.logs.append(f"EPS boost: lever {self.lever}, {self.episode_s:.2f} s, total {self.on_s:.2f} s")
    elif self.state == CLEAR and drive:
      if self.clear_left > 0:
        if b3 == GUARD:
          self.clear_left -= 1
      elif b3 == 0x00:
        self.release_left -= 1
        if self.release_left <= 0:
          self.state = IDLE
          self.in_s = 0.0
          self.logs.append("EPS boost cleared: 0xC0 + release sent, multiplier path back")
