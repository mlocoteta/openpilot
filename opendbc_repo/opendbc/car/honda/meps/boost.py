"""EPS firmware V13-BOOST authority boost (T2F Accord, angle mode): the 0xE4 byte-3 0xC window and the openpilot-side gate.

Firmware side (analysis-2017accord notes/V13-BOOST-BUILD-SPEC.md, builds/build_v13_boost_t2f.py, flash-gate handoff
2026-12-12 section 0.FORK). Guard C = (byte 3 & 0xF0) == 0xC0, disjoint from the multiplier (& 0xF8 == 0xA0) and the
telemetry select (& 0xF0 == 0xB0):
  0xC0  boost OFF, clears the request (BOOST_REQ = 0)
  0xC1  Lever A: the hold limiter (gp+0x6b64) stops decaying on a held angle, so a held turn keeps ~1.9x of its authority
        (ceiling 1996 -> 3839, under the DTC-0x15 window); no peak raise. Cleared to use (V13-BOOST adversarial pass)
  0xC2  Lever B: the firmware drives the existing V11/V12 multiplier at code 3 (x2) itself, downstream of the DTC check,
        capped by the thermal rail. This is the lever behind the old x2 / x4 resets: DRIVE-GATED (Mat 12-12 22:42Z), off
        on-road until a mode-8/9 reset drive sizes a precursor, so it also needs the arm file BOOST_B_ARM_FLAG
  0xC3  both
Any 0xC frame with the B bit clear also clears an engaged x2 (post-adversarial firmware, dash ae61fa5b / plus a4bc22fc;
handoff in the desktop repo analysis-2017accord notes/HANDOFF-2026-12-12-v13-flash-gate.md, commit fd6ca6bd).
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
  - /data/HondaEpsBoost = 1 / 2 / 3 (BOOST_FLAG; absent, 0 or anything else = off, the default). 2 / 3 without
    /data/HondaEpsBoostLeverBArmed = 1 are clamped to Lever A (logged)
  - lateral active on a DRIVE frame, SSV3 angle latch confirmed (meps/ssv3_latch.py)
  - no steerFaultTemporary / steerFaultPermanent, 0x6A2 REF_LATCHED == 1, no EPS reset in the last RESET_HOLDOFF_S
  - no driver press (carState steeringPressed)
  - vEgo <= max speed (BOOST_MAX_SPEED_FLAG, default DEFAULT_MAX_SPEED, both levers) and max(|wheel|, |planned target|) <=
    the lever's angle limit: Lever A BOOST_MAX_ANGLE_FLAG (default DEFAULT_MAX_ANGLE, 90 deg: it holds a sustained turn,
    so it is wider), Lever B BOOST_B_MAX_ANGLE_FLAG (default DEFAULT_B_MAX_ANGLE, 30 deg)
Hysteresis: it enters only SPEED_HYST / ANGLE_HYST inside the limits, held ENTER_HOLD_S with every interlock clear and no
multiplier code; it leaves at once when any interlock fails or a limit is crossed, and then needs the full hold again. With
both levers the stream is 0xC3 inside Lever B's corner (its own hysteresis and hold) and 0xC1 in the rest of Lever A's.
Defaults (no mode-8 reset data yet): 8 m/s (the V12 low-speed shortfall band 0-8 m/s); Lever B 30 deg (the design's first
cut; every V12 reset came above 40 deg); Lever A 90 deg (no extra peak current, cleared in the adversarial pass; below the
>110 deg cluster most V12 resets sat in). The files are clamped (12 m/s, A 180 deg, B 45 deg).
"""
import math

from opendbc.car import DT_CTRL

BOOST_FLAG = "/data/HondaEpsBoost"                  # 0 off (default), 1 Lever A, 2 Lever B, 3 both
BOOST_MAX_SPEED_FLAG = "/data/HondaEpsBoostMaxSpeed"   # m/s; absent / invalid = DEFAULT_MAX_SPEED
BOOST_MAX_ANGLE_FLAG = "/data/HondaEpsBoostMaxAngle"   # deg, Lever A; absent / invalid = DEFAULT_MAX_ANGLE
BOOST_B_MAX_ANGLE_FLAG = "/data/HondaEpsBoostLeverBMaxAngle"   # deg, Lever B; absent / invalid = DEFAULT_B_MAX_ANGLE
BOOST_B_ARM_FLAG = "/data/HondaEpsBoostLeverBArmed"   # "1" = Lever B allowed; anything else = levers 2 / 3 run as Lever A

GUARD = 0xC0
GUARD_MASK = 0xF0
LEVER_NAMES = {0: "off", 1: "A (hold)", 2: "B (x2)", 3: "A+B"}

DEFAULT_MAX_SPEED = 8.0     # m/s
MAX_SPEED_CAP = 12.0
DEFAULT_MAX_ANGLE = 90.0    # deg, Lever A, |wheel| and |planned target|
MAX_ANGLE_CAP = 180.0
DEFAULT_B_MAX_ANGLE = 30.0  # deg, Lever B
B_MAX_ANGLE_CAP = 45.0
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
  """Lever A, deg: a finite number > 0 clamped to MAX_ANGLE_CAP; absent / invalid / <= 0 -> DEFAULT_MAX_ANGLE."""
  return _parse_limit(text, DEFAULT_MAX_ANGLE, MAX_ANGLE_CAP)


def parse_b_max_angle(text: str | None) -> float:
  """Lever B, deg: a finite number > 0 clamped to B_MAX_ANGLE_CAP; absent / invalid / <= 0 -> DEFAULT_B_MAX_ANGLE."""
  return _parse_limit(text, DEFAULT_B_MAX_ANGLE, B_MAX_ANGLE_CAP)


def parse_armed(text: str | None) -> bool:
  """The Lever B arm file: exactly "1" (whitespace ignored) arms it; absent or anything else does not."""
  return text is not None and text.strip() == "1"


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
    self.b_max_angle = DEFAULT_B_MAX_ANGLE
    self.raw_lever = 0          # the file's lever before the Lever B arm check
    self.b_armed = False
    self.b_on = False           # Lever B bit in the stream (lever 2 / 3 while ON, inside B's corner)
    self.b_in_s = 0.0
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
             max_angle: float = DEFAULT_MAX_ANGLE, b_armed: bool = False,
             b_max_angle: float = DEFAULT_B_MAX_ANGLE) -> bool:
    """Returns `owns` for this frame (True = hold the multiplier at code 0)."""
    raw = int(lever) if lever in (1, 2, 3) else 0
    armed = bool(b_armed)
    if (raw, armed) != (self.raw_lever, self.b_armed) and raw & 2 and not armed:
      self.logs.append(f"EPS boost lever B not armed ({BOOST_B_ARM_FLAG} != 1): lever {raw} runs as lever 1 (A)")
    self.raw_lever, self.b_armed = raw, armed
    self.requested = raw if (armed or not raw & 2) else 1
    self.max_speed = min(max(float(max_speed), 0.0), MAX_SPEED_CAP)
    self.max_angle = min(max(float(max_angle), 0.0), MAX_ANGLE_CAP)
    self.b_max_angle = min(max(float(b_max_angle), 0.0), B_MAX_ANGLE_CAP)
    # the outer corner: Lever A's when A is in the request, else Lever B's
    outer = self.max_angle if self.requested & 1 or not self.requested else self.b_max_angle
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
    if not reason and ang > outer:
      reason = ANGLE

    if self.state == ON:
      if reason:
        self._leave(reason, v, ang)
      else:
        if self.requested != self.lever:
          self.logs.append(f"EPS boost lever {self.lever} -> {self.requested} ({LEVER_NAMES[self.requested]})")
          self.lever = self.requested
          if not self.lever & 2:
            self.b_on, self.b_in_s = False, 0.0
          elif not self.lever & 1:
            self.b_on = True
        self._lever_b(v, ang)
    elif self.state == IDLE:
      if not reason:
        if v > self.max_speed - SPEED_HYST:
          reason = SPEED
        elif ang > outer - ANGLE_HYST:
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

  def _lever_b(self, v, ang):
    """Lever B's own corner inside an ON episode with both levers: on after its hold, off at once (0xC1 clears the x2)."""
    if not (self.lever & 2 and self.lever & 1):
      return
    if self.b_on:
      if v > self.max_speed or ang > self.b_max_angle:
        self.b_on, self.b_in_s = False, 0.0
        self.logs.append(f"EPS boost lever B off: v {v:.2f} m/s, angle {ang:.1f} deg (limit {self.b_max_angle:g} deg), A stays")
    elif v <= self.max_speed - SPEED_HYST and ang <= self.b_max_angle - ANGLE_HYST:
      self.b_in_s += DT_CTRL
      if self.b_in_s >= ENTER_HOLD_S - 1e-6:
        self.b_on = True
        self.logs.append(f"EPS boost lever B on: v {v:.2f} m/s, angle {ang:.1f} deg")
    else:
      self.b_in_s = 0.0

  @property
  def stream_byte(self) -> int:
    return GUARD | (self.lever & 1) | (2 if self.b_on and self.lever & 2 else 0)

  def _enter(self, v, ang):
    self.state = ON
    self.lever = self.requested
    self.b_on = self.lever == 2       # B alone: its corner is the outer one; with A it waits for its own hold
    self.b_in_s = 0.0
    self.since_c_s = 0.0
    self.episode_s = 0.0
    self.episodes += 1
    self.log_s = 0.0
    self.logs.append(f"EPS boost on: lever {self.lever} ({LEVER_NAMES[self.lever]}), v {v:.2f} m/s, angle {ang:.1f} deg, "
                     f"limits {self.max_speed:g} m/s / A {self.max_angle:g} deg / B {self.b_max_angle:g} deg")

  def _leave(self, reason, v, ang):
    self.state = CLEAR
    self.b_on, self.b_in_s = False, 0.0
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
      return self.stream_byte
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
