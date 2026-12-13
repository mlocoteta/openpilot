"""0x6A5 (EPS -> openpilot, bus pt): the T2F Accord EPS's telemetry frame, kept as 8 raw bytes.

V12 / V13 / V13-BOOST firmware (fork interface spec 2026-12-13, analysis-2017accord specs/openpilot-V13-BOOST-fork-interface-
2026-12-13.md): ~246 Hz, no checksum, no counter, 16-bit fields high byte first. The DBC defines only the raw bytes B0..B7
(message EPS_TELEMETRY); every field is decoded in Python (meps/telemetry.py: the B7 tag and the per-mode layouts). The old
DIAG-firmware EPS_LIMIT_DIAG layout on this id is obsolete; decode() below still reads it from old rlogs
(openpilot/tools/lateral/eps_limit_diag.py).

Receive-only and optional: its absence is never a fault, never a fingerprint input and never a frequency check (CANParser
frequency nan). CarState keeps the latest batch on CS.eps_limit_diag: `batch` = [(t_ns, 8 bytes), ...] of the frames that
arrived since the last update (CarController's mode-9 monitor reads every frame of it), `frame_counter` = the latest B7.

Legacy DIAG layout (decode() only, big-endian):
  0-1 DELIVERED_TORQUE int16, 2-3 IQ_PEAK int16, 4 bit0 LIMIT_OVERLOAD, bit1 LIMIT_DIVERGENCE, bit2 LIMIT_SATURATION,
  bit3 LIMIT_FAULT, bits 7:4 FAULT_CODE, 5-6 EC2A_PEAK int16, 7 FRAME_COUNTER 0-255
"""

MSG = "EPS_TELEMETRY"
RAW = tuple(f"B{i}" for i in range(8))
ADDR = 0x6A5
STATUS_ADDR = 0x6A4      # EPS_CAL_STATUS: ANGLE_OUT (bytes 5-6) is the pre-clamp loop output
LATCHES = ("LIMIT_OVERLOAD", "LIMIT_DIVERGENCE", "LIMIT_SATURATION", "LIMIT_FAULT")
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
  """The latest 0x6A5 batch seen by CarState. enabled: the pt parser has the message (an angle-interlock car whose DBC
  defines it)."""
  def __init__(self, enabled: bool = False):
    self.enabled = enabled
    self.present = False        # a 0x6A5 seen since start
    self.last_ts = 0
    self.frame_counter = -1     # the latest B7 (the V12/V13 tag; the DIAG build's rolling counter)
    self.raw = bytes(8)         # the latest frame
    self.batch: list[tuple[int, bytes]] = []   # (t_ns, 8 bytes) per frame that arrived since the last update
    self.frames = 0
    self.inc_ratio = 1.0        # EMA of byte-7 +1 steps (1 = counter-like until proven a tag)
    self.arm_last = False       # any frame of the last batch had the arm bit
    self.updates_since_new = 0

  @property
  def tag_layout(self) -> bool:
    """B7 is a V12/V13 tag (mode / arm / engage ...), not a rolling counter, and the stream is fresh."""
    return (self.present and self.frames >= ARM_MIN_FRAMES and self.inc_ratio < ARM_MAX_INC_RATIO and
            self.updates_since_new <= ARM_STALE_UPDATES)

  def arm(self) -> bool | None:
    """The anti-stall arm flag of the latest 0x6A5 batch, or None when unknown (no tag-layout 0x6A5, or stale)."""
    return self.arm_last if self.tag_layout else None

  def update(self, cp, angle_out: int = 0) -> None:
    """Never faults, never changes carState. angle_out: unused (kept for the caller's signature)."""
    self.batch = []
    if not self.enabled:
      return
    ts = cp.ts_nanos.get(MSG, {}).get("B7", 0)
    if not ts or ts == self.last_ts:
      self.updates_since_new += 1
      return
    self.last_ts = ts
    self.updates_since_new = 0
    vl_all = cp.vl_all.get(MSG, {})
    cols = [[int(x) for x in vl_all.get(k, [])] for k in RAW]
    n = min(len(c) for c in cols)
    if n == 0:
      frames = [bytes(int(cp.vl[MSG][k]) & 0xFF for k in RAW)]
    else:
      frames = [bytes(c[len(c) - n + j] & 0xFF for c in cols) for j in range(n)]
    # per-frame CAN times (the parser's timestamps, aligned with vl_all), so a batch of several frames keeps its spacing
    state = getattr(cp, "message_states", {}).get(ADDR)
    stamps = list(state.timestamps)[-len(frames):] if state is not None else []
    if len(stamps) != len(frames):
      stamps = [ts] * len(frames)
    self.batch = list(zip((int(t) for t in stamps), frames, strict=True))
    prev = self.frame_counter
    for f in frames:
      c = f[7]
      if prev >= 0:
        self.inc_ratio += ARM_INC_EMA * (float(c == ((prev + 1) & 0xFF)) - self.inc_ratio)
      prev = c
    self.frames += len(frames)
    self.arm_last = any(f[7] & 0x08 for f in frames)
    self.frame_counter = frames[-1][7]
    self.raw = frames[-1]
    self.present = True
