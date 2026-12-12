"""EPS torque multiplier (T2F Accord, angle mode, EPS firmware V11+): a 3-bit code in 0xE4 byte 3 that tells the EPS to scale
its LKAS current. The firmware does all the gain switching; the steering command's range and meaning do not change.

0xE4 (5 bytes, the existing angle-mode frame): bytes 0-1 angle target, byte 2 0x4C DRIVE / 0x0D STANDBY, byte 3 the code,
byte 4 counter (bits 5:4) + Honda checksum (bits 3:0). The checksum covers byte 3: the packer computes it over the whole
frame (hondacan.honda_checksum), which is the firmware's "seed 0x1A" form, chk = -(0x1A + nibble sum of bytes 0-4 without
the checksum nibble) & 0xF (checked against every 0xE4 of route 0000003f). The EPS validates DLC, counter and checksum
first, then reads the code.
  byte 3 = 0xA0 | code, EPS guard (byte 3 & 0xF8) == 0xA0. Codes: CODE_FACTOR below (0 = 1x, 1 = 0.25x, 2 = 0.5x,
  3..7 = 2x..6x). Sent on every frame (100 Hz); the EPS falls back to 1x ~200 ms after the last valid code.

Opt-in (operator flag file MULT_FLAG, read once a second):
  - file ABSENT: byte 3 = 0x00 (the EPS runs its 1x path)
  - file present: byte 3 = 0xA0 | code on DRIVE frames while the code is not 0. The file holds the code 0-7; anything else
    (unreadable, text, out of range) is code 0 (1x).
  - 1x is always byte 3 = 0x00, never 0xA0: EPS firmware V12 reads 0x00 as "release to true 1x" (clears STAGED_CODE and
    FRESH; on V11 route 52 ran 1x but the EPS still reported code 3 on 14,144 frames, the sticky-code bug), and the SSV3 board
    (build 6) latches LKAS off only on a DRIVE frame with byte 3 = 0x00 (meps/ssv3_latch.py).
  - EPS V12 also takes 0xB0 | mode on byte 3 (telemetry select, bursts only: meps/telemetry.py); CarController puts those
    over this byte for a few frames.
The requested code goes out only when ALL of these hold, every frame; otherwise the code is 0 (0xA0, 1x):
  - a DRIVE frame (lateral active, angle build ready, the sender steering): never while disengaged, cleared on the
    disengage frame itself
  - no steerFaultTemporary / steerFaultPermanent in this cycle's carState
  - the EPS angle reference is latched (0x6A2 REF_LATCHED == 1)
  - the scale file MULT_LAT_SCALE_FLAG is absent or valid (a broken trim file fails closed to 1x)
  - the SSV3 board's angle latch is confirmed (meps/ssv3_latch.py: byte 3 = 0x00 DRIVE frames until the board reports it,
    at least 2 s); otherwise reason "ssv3_unlatched"

Lateral gain trim. In angle mode openpilot sends an angle target, not a torque: the EPS's loop turns the effort
e = target - wheel into motor current, and the multiplier scales that current, i.e. the loop gain openpilot sees. The
gain openpilot owns is that effort, the quantity the engage fade and the dwell limiter already shape:
  sent = wheel + s * (target - wheel),  s = the trim, only on frames whose code is above 1x (codes 3..7)
It never raises |e| (s <= 1) and never changes its sign (s > 0), and it does not move the steady state (e' = s * e is
zero only where e is zero, so the EPS integrator still settles the wheel on the plan); only the loop gain drops (net
factor * s). It applies after the dwell limiter and before the sender's per-frame step walk, so switching it moves the
sent angle by at most one EPS-jump / panda-jerk step per frame. Codes 1-2 (below 1x) are not trimmed.

Speed gate (12-10, route 0000004e: all 8 iq_ref clamp hits of the tight-turn episode and its reset came at ~4.3 m/s with
a 34-44 deg tracking error, i.e. low-speed large-effort saturation at 2x). The requested code goes out only above a speed
threshold v_min (MIN_SPEED_FLAG, m/s; absent = DEFAULT_MIN_SPEED). Below it the code is 0 (1x), reason "low_speed".
Only codes above 1x (3..7) are gated; codes 1-2 (below 1x) go out at any speed.
No scheduling by angle or effort: speed alone, with hysteresis and a time ramp so it does not toggle:
  - the gate opens once vEgo >= v_min + SPEED_HYST held for ENTER_HOLD_S, and closes as soon as vEgo < v_min - SPEED_HYST
  - the multiplier code is discrete (no 1.5x code), so the step is softened with the effort trim: while the gate opens,
    the trim ramps from 1/factor (net gain 1x, the same as code 0) to the configured scale over RAMP_UP_S; while it closes it
    ramps back over RAMP_DOWN_S and only then the code drops to 0. The net loop gain (factor * trim) is continuous
    through 1x <-> 2x; the trim stays within [1/factor, scale] <= 1, so it never raises the effort
  - v_min = 0 turns the gate off (the code goes out at any speed, the behaviour before the gate); an unreadable or
    invalid file means the default (the gate stays on)
The gate state follows vEgo on every frame, engaged or not, so engaging above the threshold sends the code at once.

EPS V13-BOOST (meps/boost.py): while the boost owns byte 3 (streaming 0xC1-3, or its 0xC0 clear not yet out) the code is 0,
reason "boost", and the speed-gate ramp restarts, so the code comes back through the 1x-continuous trim ramp afterwards.

Panda (safety/modes/honda.h honda_angle_tx_violation): byte 3 may carry 0xA0 | code, 0xB0 | mode or 0xC0 | lever only on a DRIVE frame
while lateral is allowed; otherwise only 0x00 or 0xA0; anything else is blocked.
"""
import math

from opendbc.car import DT_CTRL

MULT_FLAG = "/data/HondaEpsTorqueMult"             # code 0-7; absent = byte 3 stays 0x00 (today's frame)
MULT_LAT_SCALE_FLAG = "/data/HondaEpsMultLatScale"  # effort trim while the code is above 1x; absent = 1.0
MIN_SPEED_FLAG = "/data/HondaEpsMultMinSpeed"       # speed gate threshold, m/s; absent / invalid = DEFAULT_MIN_SPEED, 0 = off
DEFAULT_MIN_SPEED = 6.0   # m/s (21.6 km/h)
MIN_SPEED_MAX = 30.0
SPEED_HYST = 0.5          # open at >= v_min + 0.5 (held ENTER_HOLD_S), close at < v_min - 0.5
ENTER_HOLD_S = 0.5
RAMP_UP_S = 0.5           # effort trim 1/factor -> scale after the gate opens
RAMP_DOWN_S = 0.25        # and back before the code drops when it closes
GUARD = 0xA0
GUARD_MASK = 0xF8
CODE_FACTOR = {0: 1.0, 1: 0.25, 2: 0.5, 3: 2.0, 4: 3.0, 5: 4.0, 6: 5.0, 7: 6.0}
LAT_SCALE_MIN = 0.1     # 1/6 = 0.167 offsets the full 6x; below 0.1 the loop is too soft to hold the wheel
LOG_EVERY_S = 1.0

# why the code sent is 0 (or the frame carries no code), in priority order
FLAG_ABSENT, REQUESTED_1X, SCALE_INVALID, NOT_STEERING, SSV3_UNLATCHED, LOW_SPEED, STEER_FAULT, REF_UNLATCHED = (
  "flag_absent", "requested_1x", "scale_invalid", "lat_inactive", "ssv3_unlatched", "low_speed", "steer_fault",
  "ref_unlatched")
BOOST = "boost"   # the V13 boost owns byte 3 (meps/boost.py): code 0 until its clear has gone out


def parse_code(text: str | None) -> int | None:
  """The flag file's content: None (absent) -> None (no code byte at all); "0".."7" -> that code; anything else -> 0."""
  if text is None:
    return None
  t = text.strip()
  return int(t) if len(t) == 1 and t in "01234567" else 0


def parse_lat_scale(text: str | None) -> float | None:
  """The trim file's content: None (absent) -> 1.0; a finite number > 0 -> clamped to [LAT_SCALE_MIN, 1.0] (never raises
  authority); anything else (text, nan, inf, <= 0) -> None, which holds the code at 1x (fail closed)."""
  if text is None:
    return 1.0
  try:
    value = float(text.strip())
  except ValueError:
    return None
  if not math.isfinite(value) or value <= 0.0:
    return None
  return min(max(value, LAT_SCALE_MIN), 1.0)


def parse_min_speed(text: str | None) -> float:
  """The speed gate file's content (m/s): None (absent) -> DEFAULT_MIN_SPEED; a finite number >= 0 -> clamped to
  [0, MIN_SPEED_MAX] (0 = gate off); anything else (text, nan, inf, negative) -> DEFAULT_MIN_SPEED (the gate stays on)."""
  if text is None:
    return DEFAULT_MIN_SPEED
  try:
    value = float(text.strip())
  except ValueError:
    return DEFAULT_MIN_SPEED
  if not math.isfinite(value) or value < 0.0:
    return DEFAULT_MIN_SPEED
  return min(value, MIN_SPEED_MAX)


class SpeedGate:
  """Hysteresis + hold + ramp on vEgo. `level` in [0, 1]: 0 = closed (code 0), 1 = fully open (configured trim);
  in between the code is sent with the trim blended from 1/factor (net 1x) to the configured scale."""
  def __init__(self):
    self.open = False        # the gate's target state (after hysteresis and hold)
    self.level = 0.0
    self.above_s = 0.0
    self.v_min = DEFAULT_MIN_SPEED

  def update(self, v_ego: float, v_min: float) -> float:
    self.v_min = v_min
    if v_min <= 0.0:
      self.open, self.level, self.above_s = True, 1.0, 0.0
      return self.level
    v = float(v_ego)
    if v >= v_min + SPEED_HYST:
      self.above_s += DT_CTRL
      if self.above_s >= ENTER_HOLD_S - 1e-6:
        self.open = True
    else:
      self.above_s = 0.0
    if v < max(v_min - SPEED_HYST, 0.0):
      self.open = False
    if self.open:
      self.level = min(self.level + DT_CTRL / RAMP_UP_S, 1.0)
    else:
      self.level = max(self.level - DT_CTRL / RAMP_DOWN_S, 0.0)
    return self.level


def scale_effort(target_deg: float, wheel_deg: float, scale: float) -> float:
  """wheel + s * (target - wheel), s in [LAT_SCALE_MIN, 1]: |effort| only shrinks, its sign is kept."""
  s = min(max(float(scale), LAT_SCALE_MIN), 1.0)
  return float(wheel_deg) + s * (float(target_deg) - float(wheel_deg))


def byte3(requested: int | None, code: int) -> int:
  """0xE4 byte 3: 0xA0 | code while a code is sent, else 0x00 (no flag file, or 1x: V12's release to true 1x)."""
  return 0 if requested is None or not (code & 0x7) else GUARD | (code & 0x7)


class TorqueMult:
  """The per-frame decision. decide() before the sender update (it gives the trim the sender applies), commit() after it
  with whether the frame went out as DRIVE; then `code` is this frame's code and `byte3` its 0xE4 byte 3."""
  def __init__(self):
    self.requested = None      # the flag file's code (None = absent)
    self.code = 0              # sent this frame
    self.scale = 1.0           # trim applied this frame
    self.reason = FLAG_ABSENT  # why code is 0 ('' when the requested code is sent)
    self.byte3 = 0
    self.pending = 0
    self.pending_scale = 1.0
    self.pending_reason = FLAG_ABSENT
    self.active_s = 0.0        # total time with a code != 0 sent
    self.episode_s = 0.0
    self.gate = SpeedGate()

  @property
  def factor(self) -> float:
    return CODE_FACTOR[self.code]

  def decide(self, requested: int | None, lat_scale: float | None, lat_active: bool, steer_fault: bool,
             ref_latched: bool | None, v_ego: float = 0.0, min_speed: float = 0.0, ssv3_ready: bool = True,
             boost: bool = False) -> float:
    # min_speed 0 = no speed gate (CarController always passes the operator setting, default DEFAULT_MIN_SPEED)
    # ssv3_ready: meps/ssv3_latch.Ssv3AngleLatch.ready (CarController passes it; True = no latch to wait for)
    self.requested = requested
    level = self.gate.update(v_ego, min_speed)
    if boost:
      # boost: no code, and the trim ramp starts over once the boost has let go (net 1x -> factor * scale again)
      self.gate.level = level = 0.0 if min_speed > 0.0 else level
    reason = ""
    if requested is None:
      reason = FLAG_ABSENT
    elif requested == 0:
      reason = REQUESTED_1X
    elif boost:
      reason = BOOST
    elif lat_scale is None:
      reason = SCALE_INVALID
    elif not lat_active:
      reason = NOT_STEERING
    elif not ssv3_ready:
      reason = SSV3_UNLATCHED
    elif level <= 0.0 and CODE_FACTOR[requested] > 1.0:
      reason = LOW_SPEED
    elif steer_fault:
      reason = STEER_FAULT
    elif ref_latched is not True:
      reason = REF_UNLATCHED
    self.pending = 0 if reason else int(requested)
    self.pending_reason = reason
    trim = self.pending and CODE_FACTOR[self.pending] > 1.0
    if trim:
      scale = min(max(float(lat_scale), LAT_SCALE_MIN), 1.0)
      if level < 1.0:
        # speed gate ramp: net gain factor * trim goes from 1x (trim 1/factor) to factor * scale
        start = min(1.0 / CODE_FACTOR[self.pending], scale)
        scale = start + (scale - start) * level
      self.pending_scale = scale
    else:
      self.pending_scale = 1.0
    return self.pending_scale

  def commit(self, drive_frame: bool) -> int:
    self.code = self.pending if drive_frame else 0
    self.reason = self.pending_reason if (drive_frame or self.pending_reason) else NOT_STEERING
    self.scale = self.pending_scale if self.code else 1.0
    self.byte3 = byte3(self.requested, self.code)
    if self.code:
      self.active_s += DT_CTRL
      self.episode_s += DT_CTRL
    return self.code
