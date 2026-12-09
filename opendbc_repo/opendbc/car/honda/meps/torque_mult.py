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
  - file ABSENT: byte 3 = 0x00 on every frame, exactly today's frame (byte-identical; the EPS runs its 1x path)
  - file present: byte 3 = 0xA0 | code on DRIVE frames and 0xA0 (1x) on STANDBY frames. The file holds the code 0-7;
    anything else (unreadable, text, out of range) is code 0 (1x).
The requested code goes out only when ALL of these hold, every frame; otherwise the code is 0 (0xA0, 1x):
  - a DRIVE frame (lateral active, angle build ready, the sender steering): never while disengaged, cleared on the
    disengage frame itself
  - no steerFaultTemporary / steerFaultPermanent in this cycle's carState
  - the EPS angle reference is latched (0x6A2 REF_LATCHED == 1)
  - the scale file MULT_LAT_SCALE_FLAG is absent or valid (a broken trim file fails closed to 1x)

Lateral gain trim. In angle mode openpilot sends an angle target, not a torque: the EPS's loop turns the effort
e = target - wheel into motor current, and the multiplier scales that current, i.e. the loop gain openpilot sees. The
gain openpilot owns is that effort, the quantity the engage fade and the dwell limiter already shape:
  sent = wheel + s * (target - wheel),  s = the trim, only on frames whose code is above 1x (codes 3..7)
It never raises |e| (s <= 1) and never changes its sign (s > 0), and it does not move the steady state (e' = s * e is
zero only where e is zero, so the EPS integrator still settles the wheel on the plan); only the loop gain drops (net
factor * s). It applies after the dwell limiter and before the sender's per-frame step walk, so switching it moves the
sent angle by at most one EPS-jump / panda-jerk step per frame. Codes 1-2 (below 1x) are not trimmed.

Panda (safety/modes/honda.h honda_angle_tx_violation): byte 3 may carry 0xA0 | code only on a DRIVE frame while lateral
is allowed; otherwise only 0x00 or 0xA0; anything else is blocked.
"""
import math

from opendbc.car import DT_CTRL

MULT_FLAG = "/data/HondaEpsTorqueMult"             # code 0-7; absent = byte 3 stays 0x00 (today's frame)
MULT_LAT_SCALE_FLAG = "/data/HondaEpsMultLatScale"  # effort trim while the code is above 1x; absent = 1.0
GUARD = 0xA0
GUARD_MASK = 0xF8
CODE_FACTOR = {0: 1.0, 1: 0.25, 2: 0.5, 3: 2.0, 4: 3.0, 5: 4.0, 6: 5.0, 7: 6.0}
LAT_SCALE_MIN = 0.1     # 1/6 = 0.167 offsets the full 6x; below 0.1 the loop is too soft to hold the wheel
LOG_EVERY_S = 1.0

# why the code sent is 0 (or the frame carries no code), in priority order
FLAG_ABSENT, REQUESTED_1X, SCALE_INVALID, NOT_STEERING, STEER_FAULT, REF_UNLATCHED = (
  "flag_absent", "requested_1x", "scale_invalid", "lat_inactive", "steer_fault", "ref_unlatched")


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


def scale_effort(target_deg: float, wheel_deg: float, scale: float) -> float:
  """wheel + s * (target - wheel), s in [LAT_SCALE_MIN, 1]: |effort| only shrinks, its sign is kept."""
  s = min(max(float(scale), LAT_SCALE_MIN), 1.0)
  return float(wheel_deg) + s * (float(target_deg) - float(wheel_deg))


def byte3(requested: int | None, code: int) -> int:
  """0xE4 byte 3: 0x00 when the operator has no flag file, else 0xA0 | code."""
  return 0 if requested is None else GUARD | (code & 0x7)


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

  @property
  def factor(self) -> float:
    return CODE_FACTOR[self.code]

  def decide(self, requested: int | None, lat_scale: float | None, lat_active: bool, steer_fault: bool,
             ref_latched: bool | None) -> float:
    self.requested = requested
    reason = ""
    if requested is None:
      reason = FLAG_ABSENT
    elif requested == 0:
      reason = REQUESTED_1X
    elif lat_scale is None:
      reason = SCALE_INVALID
    elif not lat_active:
      reason = NOT_STEERING
    elif steer_fault:
      reason = STEER_FAULT
    elif ref_latched is not True:
      reason = REF_UNLATCHED
    self.pending = 0 if reason else int(requested)
    self.pending_reason = reason
    trim = self.pending and CODE_FACTOR[self.pending] > 1.0
    self.pending_scale = min(max(float(lat_scale), LAT_SCALE_MIN), 1.0) if trim else 1.0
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
