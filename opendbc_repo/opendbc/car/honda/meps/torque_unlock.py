"""EPS torque unlock (T2F Accord, angle mode, EPS firmware V11+): one level-triggered CAN bit that tells the EPS to amplify
its LKAS current (up to 6x, firmware side). Stock by default; the firmware switches gain on the tick it sees the bit and
reverts on the tick it is cleared. The steering command's range and meaning do not change.

The bit is asserted only when ALL of these hold, re-evaluated every steering frame (100 Hz, the 0xE4 cadence):
  - the car has the dwell-limiter EPS (declared T2F Accord, angle mode: dwell_limit.dwell_limit_car)
  - UNLOCK_BIT is set (below). None = no location known yet: the bit is never written, every frame is byte-identical
  - the operator flag file UNLOCK_FLAG holds exactly "1" (missing / unreadable / anything else = off)
  - the scale file UNLOCK_LAT_SCALE_FLAG is absent (scale 1.0) or holds a finite number > 0 (clamped to [LAT_SCALE_MIN, 1])
  - this frame is a DRIVE frame (lateral active, angle build ready, the sender steering)
  - no steerFaultTemporary / steerFaultPermanent in this cycle's carState
  - the EPS angle reference is latched (0x6A2 REF_LATCHED == 1)
Every frame that fails one of them sends the bit as 0; CarController logs the reason it cleared.

Lateral gain trim. In angle mode openpilot does not send a torque: 0xE4 bytes 0-1 are the angle target and the EPS's own
loop turns the error (target - wheel) into motor current. The unlock multiplies the EPS's current per unit of that error
(the plant gain) by up to 6x, so the loop gain openpilot sees rises by the same factor. The "lateral output gain" openpilot
owns is therefore the effort e = target - wheel, the quantity the engage fade and the dwell limiter already shape:
  sent = wheel + s * (target - wheel),  s = the scale, only while the bit is set this frame
It never raises |e| (s <= 1) and never changes its sign (s > 0). It does not move the steady state: e' = s * e is zero only
where e is zero, so the EPS integrator still settles the wheel on the plan; only the loop gain drops (net gain k * s for a
firmware gain k). It applies after the dwell limiter and before the sender's per-frame step walk, so the sent angle still
moves at most one EPS-jump / panda-jerk step per frame when the scale switches in or out.

Panda (safety/modes/honda.h honda_angle_tx_violation): in angle mode a steering frame must have byte 2 == 0x4C exactly and
byte 3 == 0, so ANY extra bit in 0xE4 (byte 2 bit 4, byte 3) is a TX violation today: panda drops the frame and the EPS
loses its target. A location in 0xE4 needs the panda rule changed (and a panda firmware rebuild) before UNLOCK_BIT is
filled in; see reports/2026-12-09-c4-torque-unlock.md. CarController refuses to assert a bit in 0xE4 unless
PANDA_ALLOWS_UNLOCK is True, so filling the location alone cannot make panda drop steering frames.
"""
import math
from dataclasses import dataclass

from opendbc.car import DT_CTRL

# Operator flag files, read once a second by openpilot's settings source (starpilot/car/honda/modified_eps.py). Files, not
# Params keys: a new key needs an aarch64 rebuild of the prebuilt libparams.
UNLOCK_FLAG = "/data/HondaEpsTorqueUnlock"            # "1" = unlock allowed; anything else / absent = off
UNLOCK_LAT_SCALE_FLAG = "/data/HondaEpsUnlockLatScale"  # effort scale while unlocked; absent = 1.0
LAT_SCALE_MIN = 0.1     # 1/6 = 0.167 offsets the full 6x; below 0.1 the loop is too soft to hold the wheel
LOG_EVERY_S = 1.0


@dataclass(frozen=True)
class BitLocation:
  addr: int      # CAN id
  byte: int      # byte offset in the frame (0 = first)
  bit: int       # bit in that byte, 0 = LSB
  bus: str       # "lkas": the bus CarController sends 0xE4 on (CanBus.lkas)


# >>> FILL IN when the firmware trace gives the location, e.g. BitLocation(addr=0xE4, byte=3, bit=0, bus="lkas"). <<<
# None = unlock disabled: no bit is written, every frame is byte-identical to the build without this module.
UNLOCK_BIT: BitLocation | None = None

# panda's angle-mode rule blocks every 0xE4 frame with an extra bit (see the module doc). Set True only together with the
# panda change that admits the unlock bit on DRIVE frames, and after the panda firmware is rebuilt.
PANDA_ALLOWS_UNLOCK = False

# clear reasons, in priority order (the first that applies is logged)
NO_LOCATION, PANDA_BLOCKS, FLAG_OFF, SCALE_INVALID, NOT_STEERING, STEER_FAULT, REF_UNLATCHED = (
  "no_bit_location", "panda_blocks_bit", "flag_off", "scale_invalid", "lat_inactive", "steer_fault", "ref_unlatched")


def parse_lat_scale(text: str | None) -> float | None:
  """The scale file's content: None (absent) -> 1.0; a finite number > 0 -> clamped to [LAT_SCALE_MIN, 1.0] (never raises
  authority); anything else (text, nan, inf, <= 0) -> None, which keeps the unlock off (fail closed)."""
  if text is None:
    return 1.0
  try:
    value = float(text.strip())
  except ValueError:
    return None
  if not math.isfinite(value) or value <= 0.0:   # outside (0, 1]'s lower end: a typo, not a trim
    return None
  return min(max(value, LAT_SCALE_MIN), 1.0)


def scale_effort(target_deg: float, wheel_deg: float, scale: float) -> float:
  """wheel + s * (target - wheel), s in [LAT_SCALE_MIN, 1]: |effort| only shrinks, its sign is kept."""
  s = min(max(float(scale), LAT_SCALE_MIN), 1.0)
  return float(wheel_deg) + s * (float(target_deg) - float(wheel_deg))


def location_usable(loc: BitLocation | None = None, panda_allows: bool | None = None) -> str:
  """'' when the bit can be written, else the reason it cannot."""
  loc = UNLOCK_BIT if loc is None else loc
  panda_allows = PANDA_ALLOWS_UNLOCK if panda_allows is None else panda_allows
  if loc is None:
    return NO_LOCATION
  if loc.addr == 0xE4 and not panda_allows:
    return PANDA_BLOCKS
  return ""


def set_bit(dat: bytes, loc: BitLocation, on: bool) -> bytes:
  """The frame with the unlock bit set / cleared and, on a Honda frame (last-byte nibble checksum), the checksum redone."""
  from opendbc.car.honda.hondacan import honda_checksum
  b = bytearray(dat)
  mask = 1 << loc.bit
  b[loc.byte] = (b[loc.byte] | mask) if on else (b[loc.byte] & ~mask & 0xFF)
  if bytes(b) == bytes(dat):
    return bytes(dat)
  b[-1] &= 0xF0
  b[-1] |= honda_checksum(loc.addr, None, b)
  return bytes(b)


class TorqueUnlock:
  """The per-frame decision. decide() before the sender update (it gives the scale the sender applies), commit() after it
  with whether the frame went out as DRIVE; `active` is the bit for this frame."""
  def __init__(self, loc: BitLocation | None = None, panda_allows: bool | None = None):
    self.loc = UNLOCK_BIT if loc is None else loc
    self.panda_allows = PANDA_ALLOWS_UNLOCK if panda_allows is None else panda_allows
    self.active = False
    self.scale = 1.0          # applied this frame (1.0 whenever not active)
    self.reason = NO_LOCATION  # why it is clear ('' while active)
    self.pending = False
    self.pending_scale = 1.0
    self.active_s = 0.0        # total time asserted since start (for the log)
    self.episode_s = 0.0

  def decide(self, flag_on: bool, lat_scale: float | None, lat_active: bool, steer_fault: bool,
             ref_latched: bool | None) -> float:
    reason = location_usable(self.loc, self.panda_allows)
    if not reason:
      if not flag_on:
        reason = FLAG_OFF
      elif lat_scale is None:
        reason = SCALE_INVALID
      elif not lat_active:
        reason = NOT_STEERING
      elif steer_fault:
        reason = STEER_FAULT
      elif ref_latched is not True:
        reason = REF_UNLATCHED
    self.pending = not reason
    self.reason = reason
    self.pending_scale = min(max(float(lat_scale), LAT_SCALE_MIN), 1.0) if self.pending else 1.0
    return self.pending_scale

  def commit(self, drive_frame: bool) -> bool:
    self.active = bool(self.pending and drive_frame)
    if self.pending and not drive_frame:
      self.reason = NOT_STEERING
    self.scale = self.pending_scale if self.active else 1.0
    if self.active:
      self.active_s += DT_CTRL
      self.episode_s += DT_CTRL
    return self.active

  def apply(self, dat: bytes) -> bytes:
    """The frame at self.loc.addr with this frame's bit. No location: the frame unchanged."""
    if self.loc is None or location_usable(self.loc, self.panda_allows):
      return dat
    return set_bit(dat, self.loc, self.active)
