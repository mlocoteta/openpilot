"""Build 0x15 EPS reset watch (Stage 0 of the reset-lockout experiment): decode, detect, name. Receive-only.

On the T2F Accord's build 0x15 EPS an angle command held high at a large wheel angle trips the EPS's stock anti-stall
protection; the EPS chops its motor output for ~0.9 s and then its ECU resets. The reset clears the angle loop's captured
reference, so the loop gain drops to 0 and the EPS steers nothing until the wheel is back within +-5.0 deg of centre and
held nearly still (a firmware constant). openpilot already refuses to steer while REF_LATCHED is 0
(meps/linear_angle.py "linear_angle_not_aligned" -> steerFaultTemporary); this module adds what the driver and the logs
were missing:

  - the 0x6A2 fields openpilot did not keep (LOOP_RUNNING, INTEGRATOR) and the 0x6A4 loop gain (byte 2 high nibble),
    decoded only while 0x6A4 reports build 0x15 (the layout is build-specific);
  - a reset detector: a gap > RESET_GAP_NS between consecutive 0x6A2 frames (median spacing 10.1 ms) followed by COUNTER
    resuming at exactly 1 (the init-to-zero-then-first-increment of a reboot). Route 0000003f: gaps 107.8-111.2 ms, counter
    1 after each, 3 of 3; a 250 ms threshold misses all of them. `reset_count` is monotonic for the drive;
  - a carlog line (cloudlog -> rlog) on every reset and on every REF_LATCHED change, so a drive's resets per engaged minute
    can be counted from the rlog alone (tools/lateral/eps_reset_watch.py also recomputes them from the raw CAN).

No cereal, Params or native change. The alert text lives in eps_fault_text ("EPS needs recentering: straighten the wheel").
"""
from opendbc.car.carlog import carlog

LINEAR_MSG = "EPS_LINEAR_ANGLE"
LINEAR_ADDR = 0x6A2
STATUS_MSG = "EPS_CAL_STATUS"
RESET_BUILDS = {0x15}        # builds whose 0x6A2 / 0x6A4 layout this decodes (BUILD_ID 21)
RESET_GAP_NS = 60_000_000    # 60 ms: 6x the 10.1 ms median 0x6A2 spacing; observed reset gaps 100-111 ms
RESET_COUNTER = 1            # COUNTER of the first 0x6A2 frame after an EPS reboot


def gain_nibble(gain_reason_byte: int) -> int:
  """0x6A4 byte 2: loop gain in bits 7:4 (REASON in 3:0). 0 whenever REF_LATCHED is 0."""
  return (int(gain_reason_byte) >> 4) & 0xF


def decode_6a2(dat: bytes) -> dict:
  """Hand decoder for an 8-byte 0x6A2 frame (tools and tests; carstate reads the DBC signals). Angles in carState
  degrees (DBC factor -0.1)."""
  def s16(i):
    return int.from_bytes(dat[i:i + 2], "big", signed=True)
  return dict(linear_angle=-0.1 * s16(0), published_angle=-0.1 * s16(2), integrator=s16(4),
              loop_running=bool(dat[6] & 0x1), ref_latched=bool(dat[6] & 0x2),
              counter=(dat[7] >> 4) & 0x3, checksum=dat[7] & 0xF)


IQ_CLAMP = 22016   # V11 current clamp on 0x6A5 iq_ref


def decode_6a5(dat: bytes) -> dict:
  """Hand decoder for an 8-byte 0x6A5 frame (EPS firmware V11 current status, bus 0 at ~98.6 Hz; it is relayed on src 0 /
  2 / 130, use src 0). B0:B1 current cap u16 (32767 = slack), B2:B3 iq_ref s16 (clamped at +-IQ_CLAMP), B4 iq_meas high
  byte s8, B5 mix_out high byte s8, B6 driver-demand high byte s8, B7 = code (bits 2:0, the multiplier code the EPS is
  applying) | arm << 3 | engage << 4 | mixen << 5 | fresh << 6. V11 only: on V12 B7 bits 2:0 are the telemetry mode and the
  layout depends on it (meps/telemetry.decode_6a5_v12; its mode 0 is this layout without the code)."""
  def s8(i):
    return dat[i] - 256 if dat[i] >= 128 else dat[i]
  b7 = dat[7]
  return dict(cap=int.from_bytes(dat[0:2], "big"), iq_ref=int.from_bytes(dat[2:4], "big", signed=True),
              iq_meas_hi=s8(4), mix_out_hi=s8(5), driver_hi=s8(6), code=b7 & 0x7, arm=bool(b7 & 0x08),
              engage=bool(b7 & 0x10), mixen=bool(b7 & 0x20), fresh=bool(b7 & 0x40))


class ResetDetector:
  """Counts EPS reboots from the 0x6A2 stream. update() takes one frame (its time and COUNTER) and returns True when that
  frame is the first after a reset."""
  def __init__(self, gap_ns: int = RESET_GAP_NS):
    self.gap_ns = gap_ns
    self.last_ns = None
    self.count = 0
    self.last_gap_ns = 0

  def update(self, t_ns: int, counter: int) -> bool:
    gap = None if self.last_ns is None else t_ns - self.last_ns
    self.last_ns = t_ns
    if gap is not None and gap > self.gap_ns and int(counter) == RESET_COUNTER:
      self.count += 1
      self.last_gap_ns = gap
      return True
    return False


class EpsResetWatch:
  """carstate, every update after LinearAngle: the decoded fields, the reset count, and carlog lines. Never faults."""
  def __init__(self, enabled: bool):
    self.enabled = enabled
    self.detector = ResetDetector()
    self.active = False           # 0x6A4 reports a build this decodes
    self.ref_latched = None       # REF_LATCHED of the last 0x6A2 (None before the first)
    self.loop_running = False
    self.linear_angle_deg = 0.0
    self.integrator = 0
    self.loop_gain = 0
    self.last_ts = 0
    self.last_status_ts = 0

  @property
  def reset_count(self) -> int:
    return self.detector.count

  def update(self, cp, build_id: int, v_ego: float = 0.0) -> None:
    if not self.enabled:
      return
    self.active = build_id in RESET_BUILDS
    if not self.active:
      return
    sts = cp.ts_nanos[STATUS_MSG]["COUNTER"]
    if sts and sts != self.last_status_ts:
      self.last_status_ts = sts
      self.loop_gain = int(cp.vl[STATUS_MSG].get("LOOP_GAIN", 0)) & 0xF
    ts = cp.ts_nanos[LINEAR_MSG]["COUNTER"]
    if not ts or ts == self.last_ts:
      return
    self.last_ts = ts
    counters = list(cp.vl_all[LINEAR_MSG]["COUNTER"]) or [cp.vl[LINEAR_MSG]["COUNTER"]]
    # each frame at its own CAN time (the parser's per-frame timestamps, aligned with vl_all), so a late card update that
    # brings several 0x6A2 frames at once is not a gap
    state = cp.message_states.get(LINEAR_ADDR)
    stamps = list(state.timestamps)[-len(counters):] if state is not None else []
    if len(stamps) != len(counters):
      stamps = [ts] * len(counters)
    for t, c in zip(stamps, counters, strict=True):
      if self.detector.update(t, c):
        carlog.warning(f"EPS reset #{self.detector.count}: 0x6A2 gap {self.detector.last_gap_ns / 1e6:.1f} ms, counter resumed at 1, "
                       f"v_ego {v_ego:.1f} m/s")
    vl = cp.vl[LINEAR_MSG]
    self.linear_angle_deg = float(vl["LINEAR_ANGLE"])
    self.integrator = int(vl.get("INTEGRATOR", 0))
    self.loop_running = bool(vl.get("LOOP_RUNNING", 0))
    latched = bool(vl.get("REF_LATCHED", 1))
    if latched != self.ref_latched:
      if self.ref_latched is not None or not latched:
        carlog.warning(f"EPS REF_LATCHED {int(latched)}: published {float(vl['PUBLISHED_ANGLE']):.1f} deg, "
                       f"loop gain {self.loop_gain}, resets {self.detector.count}, v_ego {v_ego:.1f} m/s")
      self.ref_latched = latched
