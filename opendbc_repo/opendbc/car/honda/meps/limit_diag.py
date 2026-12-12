"""0x6A5 EPS_LIMIT_DIAG (EPS -> openpilot, ~50 Hz, bus pt): the DIAG angle firmware's limiter/fault telemetry. Spec:
analysis-2017accord specs/openpilot-diagnostic-messages.md (2017 Accord T2F angle EPS).

Receive-only and optional. Only the DIAG firmware build sends it, so its absence is never a fault, never a fingerprint
input and never a frequency check (CANParser frequency nan). The frame has no Honda checksum and no COUNTER signal
(byte 7 FRAME_COUNTER is a plain signal), so CANParser validates neither. Nothing here touches carState or the
controls: CarState keeps the last frame on CS.eps_limit_diag and writes a carlog line (cloudlog -> rlog logMessage)
when a limiter latch, the fault code or the frame-counter continuity changes. Raw rlogs carry every frame anyway;
openpilot/tools/lateral/eps_limit_diag.py decodes 0x6A5 next to 0x6A4 ANGLE_OUT from them.

Byte layout (big-endian signals):
  0-1 DELIVERED_TORQUE int16: the motor-torque command after every clamp / current rolloff / output envelope
  2-3 IQ_PEAK int16: max |motor current| since the previous frame
  4   bit0 LIMIT_OVERLOAD, bit1 LIMIT_DIVERGENCE, bit2 LIMIT_SATURATION, bit3 LIMIT_FAULT, bits 7:4 FAULT_CODE
  5-6 EC2A_PEAK int16: max |DELIVERED_TORQUE| since the previous frame
  7   FRAME_COUNTER 0-255, rolling
IQ_PEAK / EC2A_PEAK are magnitudes; -32768 stays negative in int16 and means ">= 32767" (peak_magnitude).
"""
from opendbc.car.carlog import carlog

MSG = "EPS_LIMIT_DIAG"
ADDR = 0x6A5
STATUS_ADDR = 0x6A4      # EPS_CAL_STATUS: ANGLE_OUT (bytes 5-6) is the pre-clamp loop output
LATCHES = ("LIMIT_OVERLOAD", "LIMIT_DIVERGENCE", "LIMIT_SATURATION", "LIMIT_FAULT")
GAP_LOG_NS = 1_000_000_000   # at most one gap-only log line per second (a reset or a noisy bus)
# The anti-stall arm flag (byte 7 bit 3) of the V11 / V12 telemetry firmware, whose byte 7 is a tag (mode / code | arm << 3 |
# engage << 4 | ...), not the DIAG build's rolling FRAME_COUNTER. Told apart by the stream: a counter steps by +1 on nearly every
# frame, a tag almost never. The arm is reported only once ARM_MIN_FRAMES frames were seen with an EMA of +1 steps below
# ARM_MAX_INC_RATIO, and only while a 0x6A5 arrived in the last ARM_STALE_UPDATES CarState updates (meps/stall_guard.py uses it).
ARM_MIN_FRAMES = 20
ARM_MAX_INC_RATIO = 0.5
ARM_INC_EMA = 0.05
ARM_STALE_UPDATES = 10      # CarState updates (100 Hz) without a new 0x6A5: unknown
FAULT_CODES = {0: "none", 1: "following_error", 2: "can_stale", 3: "disengaged"}   # higher: internal/state


def _s16(dat, i: int) -> int:
  return int.from_bytes(bytes(dat[i:i + 2]), "big", signed=True)


def peak_magnitude(v: int) -> int:
  """IQ_PEAK / EC2A_PEAK as a magnitude: -32768 (the one value |x| does not fit int16) reads as 32768 (>= 32767)."""
  return 32768 if int(v) == -32768 else abs(int(v))


def fault_name(code: int) -> str:
  return FAULT_CODES.get(int(code), f"internal_{int(code)}")


def decode(dat) -> dict:
  """Hand decoder for one 0x6A5 payload; same values as the DBC (test_eps_limit_diag checks they agree)."""
  if len(dat) != 8:
    raise ValueError(f"0x6A5 is 8 bytes, got {len(dat)}")
  b4 = dat[4]
  return {
    "DELIVERED_TORQUE": _s16(dat, 0),
    "IQ_PEAK": _s16(dat, 2),
    "LIMIT_OVERLOAD": b4 & 1,
    "LIMIT_DIVERGENCE": (b4 >> 1) & 1,
    "LIMIT_SATURATION": (b4 >> 2) & 1,
    "LIMIT_FAULT": (b4 >> 3) & 1,
    "FAULT_CODE": (b4 >> 4) & 0xF,
    "EC2A_PEAK": _s16(dat, 5),
    "FRAME_COUNTER": dat[7],
  }


def decode_angle_out(dat) -> int:
  """0x6A4 EPS_CAL_STATUS ANGLE_OUT (bytes 5-6, int16 BE): the loop output written to the 0xE4 torque latch."""
  return _s16(dat, 5)


class EpsLimitDiag:
  """Last 0x6A5 seen by CarState. enabled: the pt parser has the message (an angle-interlock car whose DBC defines it)."""
  def __init__(self, enabled: bool = False):
    self.enabled = enabled
    self.present = False        # a 0x6A5 seen since start: this is the DIAG firmware
    self.last_ts = 0
    self.delivered_torque = 0
    self.iq_peak = 0
    self.ec2a_peak = 0
    self.latches: tuple[int, ...] = (0, 0, 0, 0)
    self.fault_code = 0
    self.frame_counter = -1
    self.dropped = 0            # frames missing by FRAME_COUNTER gaps since start
    self.last_gap_log_ts = 0
    self.angle_out = 0          # 0x6A4 ANGLE_OUT at the last 0x6A5 (pre-clamp)
    self.frames = 0
    self.inc_ratio = 1.0        # EMA of byte-7 +1 steps (1 = counter-like until proven a tag)
    self.arm_last = False       # any frame of the last batch had the arm bit

    self.updates_since_new = 0

  def arm(self) -> bool | None:
    """The anti-stall arm flag of the latest 0x6A5 batch, or None when unknown (no tag-layout 0x6A5, or stale)."""
    if not self.present or self.frames < ARM_MIN_FRAMES or self.inc_ratio >= ARM_MAX_INC_RATIO:
      return None
    if self.updates_since_new > ARM_STALE_UPDATES:
      return None
    return self.arm_last

  @property
  def limited_by(self) -> int:
    """ANGLE_OUT - DELIVERED_TORQUE: what the firmware's clamps / rolloff / envelope removed from the loop output."""
    return self.angle_out - self.delivered_torque

  def update(self, cp, angle_out: int = 0) -> None:
    """Never faults, never changes carState. angle_out: EpsCalStatus.angle_out of the same cycle."""
    if not self.enabled:
      return
    ts = cp.ts_nanos.get(MSG, {}).get("FRAME_COUNTER", 0)
    if not ts or ts == self.last_ts:
      self.updates_since_new += 1
      return
    self.last_ts = ts
    self.updates_since_new = 0
    vl = cp.vl[MSG]
    latches = tuple(int(vl[k]) for k in LATCHES)
    fault_code = int(vl["FAULT_CODE"])
    # every frame of this batch (two 50 Hz frames can land in one 100 Hz update), so only real gaps count
    counters = [int(c) for c in cp.vl_all.get(MSG, {}).get("FRAME_COUNTER", [])] or [int(vl["FRAME_COUNTER"])]
    gap, prev = 0, self.frame_counter
    for c in counters:
      if prev >= 0:
        gap += (c - prev - 1) & 0xFF
        self.inc_ratio += ARM_INC_EMA * (float(c == ((prev + 1) & 0xFF)) - self.inc_ratio)
      prev = c
    self.frames += len(counters)
    self.arm_last = any(c & 0x08 for c in counters)
    counter = counters[-1]
    self.delivered_torque, self.iq_peak, self.ec2a_peak = int(vl["DELIVERED_TORQUE"]), int(vl["IQ_PEAK"]), int(vl["EC2A_PEAK"])
    self.angle_out = int(angle_out)
    first = not self.present
    self.present = True
    self.dropped += gap
    changed = first or latches != self.latches or fault_code != self.fault_code
    self.latches, self.fault_code, self.frame_counter = latches, fault_code, counter
    gap_log = gap and ts - self.last_gap_log_ts >= GAP_LOG_NS
    if gap_log:
      self.last_gap_log_ts = ts
    if changed or gap_log:
      set_ = [k[6:].lower() for k, v in zip(LATCHES, latches, strict=True) if v] or ["none"]
      parts = [f"EPS_LIMIT_DIAG: latches {'+'.join(set_)} fault {fault_name(fault_code)}",
               f"delivered {self.delivered_torque} angle_out {self.angle_out}",
               f"iq_peak {peak_magnitude(self.iq_peak)} ec2a_peak {peak_magnitude(self.ec2a_peak)} counter {counter}"]
      if gap:
        parts.append(f"gap {gap}")
      if first:
        parts.append("(first frame: DIAG firmware)")
      carlog.warning(" ".join(parts))
