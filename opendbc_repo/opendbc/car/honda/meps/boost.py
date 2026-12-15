"""EPS firmware V13-BOOST authority boost (T2F Accord, angle mode): the 0xE4 byte-3 0xC window, the openpilot-side gate,
the per-frame byte-3 priority scheduler and the mode-9 monitor.

Authoritative spec: V13-BOOST fork interface 2026-12-13 (analysis-2017accord specs/openpilot-V13-BOOST-fork-interface-
2026-12-13.md; workspace copy specs/2026-12-13-v13-boost-fork-handoff.md). All values were measured on the built image.

0xE4 data[3] (inside the Honda checksum: hondacan sets it in the packer, which recomputes the checksum; never patched after):
  0x00         stock. Releases the raw multiplier. Does NOT turn the boost off
  0xB0-0xB9    telemetry mode 0-9 select (meps/telemetry.py), latched until an EPS reset (back to mode 0)
  0xC0         boost off, within ~2 ms
  0xC1         Lever A: stops the held-turn authority derate (counter 0x6b64). No extra peak current. Cleared for testing
  0xC2 / 0xC3  Lever B (x2) / A+B: NOT cleared. LEVER_B_CLEARED is False and panda blocks both (HONDA_BOOST_LEVER_B_ALLOWED 0)
  never        0xA0-0xA7 (raw multiplier, bypasses every boost interlock), 0xBA-0xBF, 0xC4-0xCF (firmware takes d3 & 3)
Timing: the boost needs a continuous 0xC1 stream; each frame keeps it alive ~203 ms; it becomes active ~24 ms after the first
frame. To stop: 0xC0 for 2-3 frames (CLEAR_FRAMES); a stopped stream also ends it, but only after ~203 ms.

Per-frame priority (schedule_byte3), one data[3] per frame, on a ready DRIVE frame (a STANDBY frame carries only a mode
select, else 0x00; panda allows nothing else there):
  1. the 0x6A5 mode != the wanted mode: 0xB0 | mode, at most once per ~100 ms (telemetry.TeleSelect); does not interrupt
     the boost (its ~203 ms freshness spans the frame)
  2. boost wanted and the gates pass: 0xC0 | lever (0xC1)
  3. boost just ended: 0xC0 until CLEAR_FRAMES of them went out
  4. 0x00

Gates (openpilot side; the firmware gates on fault, override, loop state and voltage headroom, not on speed or angle). The
boost runs only while ALL hold:
  - /data/HondaEpsBoost = 1 (BOOST_FLAG; absent / 0 / anything else = off, the default). 2 / 3 run as 1 (Lever B not cleared)
  - lateral active on a DRIVE frame, SSV3 angle latch confirmed (meps/ssv3_latch.py)
  - 0x6A2 byte 6 bit 1 REF_LATCHED == 1 and bit 0 LOOP_RUNNING == 1
  - not steeringPressed
  - no steerFaultTemporary / steerFaultPermanent, no EPS reset in the last RESET_HOLDOFF_S
  - vEgo <= BOOST_MAX_SPEED_FLAG (default DEFAULT_MAX_SPEED) and max(|wheel|, |planned target|) <= BOOST_MAX_ANGLE_FLAG
    (default DEFAULT_MAX_ANGLE = 175 deg since 2026-12-14; it was 40 deg for the first V13-BOOST test)
  - no mode-9 MULT == 3 fault this drive (Mode9Monitor: x2 applied without 0xC2 / 0xC3 -> stop at once, report, stay off)
The existing effort guards (dwell limit / 0x6A2 + 0x6A5 stall guard, meps/dwell_limit.py, meps/stall_guard.py) are unchanged
and run with the boost on or off.
Hysteresis: it enters only SPEED_HYST / ANGLE_HYST inside the limits, held ENTER_HOLD_S with every interlock clear; it
leaves at once when any interlock fails or a limit is crossed, and then needs the full hold again.
"""
import math

from opendbc.car import DT_CTRL

BOOST_FLAG = "/data/HondaEpsBoost"                  # 0 off (default), 1 Lever A; 2 / 3 run as 1 until Lever B is cleared
BOOST_MAX_SPEED_FLAG = "/data/HondaEpsBoostMaxSpeed"   # m/s; absent / invalid = DEFAULT_MAX_SPEED
BOOST_MAX_ANGLE_FLAG = "/data/HondaEpsBoostMaxAngle"   # deg; absent / invalid = DEFAULT_MAX_ANGLE
BOOST_B_MAX_ANGLE_FLAG = "/data/HondaEpsBoostLeverBMaxAngle"   # deg, Lever B (only once cleared)
BOOST_B_ARM_FLAG = "/data/HondaEpsBoostLeverBArmed"   # "1" = Lever B allowed (only once cleared)

# Lever B (0xC2 / 0xC3) is not cleared by the firmware owner: 2 / 3 always run as Lever A. Flip only together with panda's
# HONDA_BOOST_LEVER_B_ALLOWED (safety/modes/honda.h); otherwise panda blocks the frame.
LEVER_B_CLEARED = False

GUARD = 0xC0
GUARD_MASK = 0xF0
BOOST_OFF = 0xC0
LEVER_NAMES = {0: "off", 1: "A (hold)", 2: "B (x2)", 3: "A+B"}

DEFAULT_MAX_SPEED = 8.0     # m/s
MAX_SPEED_CAP = 12.0
# deg, |wheel| and |planned target|. 40 (V13-BOOST first test window) -> 175 (V14 handoff item 4, 2026-12-14: the stuck turns
# and resets were at 80-170 deg and 5-7 m/s, outside the old window). The lever itself stays off (/data/HondaEpsBoost 0).
DEFAULT_MAX_ANGLE = 175.0
MAX_ANGLE_CAP = 180.0
DEFAULT_B_MAX_ANGLE = 30.0  # deg, Lever B
B_MAX_ANGLE_CAP = 45.0
SPEED_HYST = 0.5            # enter at <= limit - 0.5 m/s, leave at > limit
ANGLE_HYST = 5.0            # enter at <= limit - 5 deg, leave at > limit
ENTER_HOLD_S = 0.3
RESET_HOLDOFF_S = 10.0      # after an EPS reset (0x6A2 reset detector) no boost for this long
CLEAR_FRAMES = 3            # 0xC0 frames on gate-out (spec: 2-3)
STREAM_MAX_GAP_S = 0.15     # the firmware's freshness lasts ~203 ms; the stream must never pause longer than this
LOG_EVERY_S = 1.0

IDLE, ON, CLEAR = "idle", "on", "clear"

# why the boost is not on (the first that applies)
(OFF, NOT_STEERING, SSV3_UNLATCHED, STEER_FAULT, REF_UNLATCHED, LOOP_STOPPED, EPS_RESET, OVERRIDE, SPEED, ANGLE,
 MULT_ACTIVE, HOLD, FAULT_LATCHED) = (
  "off", "lat_inactive", "ssv3_unlatched", "steer_fault", "ref_unlatched", "loop_stopped", "eps_reset", "override", "speed",
  "angle", "mult_active", "hold", "fault_latched")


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


def schedule_byte3(drive_ready: bool, select: int | None, boost: int | None, standby: bool = False) -> int:
  """The spec's per-frame priority: a mode select, else the boost's byte (stream 0xC1 or the 0xC0 clear), else 0x00. A ready
  DRIVE frame may carry any of them; a STANDBY frame only a telemetry select 0xB0-0xBB (panda profile 9, V14-NOSTALL
  handoff 2026-12-14; 0xBA / 0xBB V15 modes 10 / 11, which panda has allowed there since 53f649c3ed); anything else 0x00."""
  if not drive_ready:
    if standby and select is not None and 0xB0 <= select <= 0xBB:
      return select
    return 0x00
  if select is not None:
    return select
  if boost is not None:
    return boost
  return 0x00


class Boost:
  """Per frame: decide() (the gate), commit() (this frame's boost byte or None), then note_sent() with the byte 3 that
  actually went out (a mode select may have taken the frame). Log lines are queued on `logs`."""
  def __init__(self):
    self.state = IDLE
    self.lever = 0              # the lever streamed while ON
    self.requested = 0          # the lever that may run (Lever B folded into A while not cleared / armed)
    self.reason = OFF           # why not ON ('' while ON)
    self.in_s = 0.0             # time inside the entry corner with every interlock clear
    self.clear_left = 0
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
    self.raw_lever = 0          # the file's lever
    self.b_armed = False
    self.fault = ""             # a latched stop for the rest of the drive (mode-9 MULT == 3)
    self.last_c_sent = None     # the last 0xC byte that went out (what the EPS's REQ should show), None before any
    self.last_v = self.last_ang = 0.0
    self.logs: list[str] = []

  @property
  def owns(self) -> bool:
    """The boost has a byte to send (ON, or its clear has not gone out yet)."""
    return self.state != IDLE

  @property
  def stream_byte(self) -> int:
    return GUARD | (self.lever & 1) | (self.lever & 2 if LEVER_B_CLEARED else 0)

  def fault_stop(self, why: str) -> None:
    """Stop at once (0xC0 on the next frames) and stay off for the rest of the drive (card restart clears it)."""
    if not self.fault:
      self.fault = why
      self.logs.append(f"EPS boost FAULT STOP: {why}; boost off for the rest of this drive")
    if self.state == ON:
      self._leave(FAULT_LATCHED, self.last_v, self.last_ang)
    self.reason = FAULT_LATCHED

  def _interlock(self, lat_active, ssv3_ready, steer_fault, ref_latched, loop_running, pressed) -> str:
    if self.requested == 0:
      return OFF
    if self.fault:
      return FAULT_LATCHED
    if not lat_active:
      return NOT_STEERING
    if not ssv3_ready:
      return SSV3_UNLATCHED
    if steer_fault:
      return STEER_FAULT
    if ref_latched is not True:
      return REF_UNLATCHED
    if loop_running is not True:
      return LOOP_STOPPED
    if self.since_reset_s < RESET_HOLDOFF_S - 1e-6:
      return EPS_RESET
    if pressed:
      return OVERRIDE
    return ""

  def decide(self, lever: int, lat_active: bool, steer_fault: bool, ref_latched: bool | None, pressed: bool,
             v_ego: float, wheel_deg: float, target_deg: float, ssv3_ready: bool = True, mult_code: int = 0,
             reset_count: int | None = None, max_speed: float = DEFAULT_MAX_SPEED,
             max_angle: float = DEFAULT_MAX_ANGLE, b_armed: bool = False,
             b_max_angle: float = DEFAULT_B_MAX_ANGLE, loop_running: bool | None = True) -> bool:
    """The gate for this frame. Returns `owns` (the boost has a byte this frame)."""
    raw = int(lever) if lever in (1, 2, 3) else 0
    armed = bool(b_armed)
    b_ok = LEVER_B_CLEARED and armed
    if (raw, armed) != (self.raw_lever, self.b_armed) and raw & 2 and not b_ok:
      why = "Lever B not cleared (V13-BOOST spec)" if not LEVER_B_CLEARED else f"{BOOST_B_ARM_FLAG} != 1"
      self.logs.append(f"EPS boost lever {raw}: {why}, runs as lever 1 (A)")
    self.raw_lever, self.b_armed = raw, armed
    self.requested = raw if (b_ok or not raw & 2) else (1 if raw else 0)
    self.max_speed = min(max(float(max_speed), 0.0), MAX_SPEED_CAP)
    self.max_angle = min(max(float(max_angle), 0.0), MAX_ANGLE_CAP)
    self.b_max_angle = min(max(float(b_max_angle), 0.0), B_MAX_ANGLE_CAP)
    limit = self.max_angle if self.requested & 1 or not self.requested else self.b_max_angle
    self.since_reset_s += DT_CTRL
    if reset_count is not None:
      if self.reset_count is not None and reset_count != self.reset_count:
        self.since_reset_s = 0.0
        self.eps_reset()
      self.reset_count = reset_count

    v = abs(float(v_ego))
    ang = max(abs(float(wheel_deg)), abs(float(target_deg)))
    if not (math.isfinite(v) and math.isfinite(ang)):
      v, ang = math.inf, math.inf
    self.last_v, self.last_ang = v, ang
    reason = self._interlock(lat_active, ssv3_ready, steer_fault, ref_latched, loop_running, pressed)
    if not reason and v > self.max_speed:
      reason = SPEED
    if not reason and ang > limit:
      reason = ANGLE

    if self.state == ON:
      if reason:
        self._leave(reason, v, ang)
      elif self.requested != self.lever:
        self.logs.append(f"EPS boost lever {self.lever} -> {self.requested} ({LEVER_NAMES[self.requested]})")
        self.lever = self.requested
    else:
      if not reason:
        if v > self.max_speed - SPEED_HYST:
          reason = SPEED
        elif ang > limit - ANGLE_HYST:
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
    self.clear_left = 0
    self.since_c_s = 0.0
    self.episode_s = 0.0
    self.episodes += 1
    self.log_s = 0.0
    self.logs.append(f"EPS boost on: lever {self.lever} ({LEVER_NAMES[self.lever]}), byte 0x{self.stream_byte:02X}, "
                     f"v {v:.2f} m/s, angle {ang:.1f} deg, limits {self.max_speed:g} m/s / {self.max_angle:g} deg")

  def _leave(self, reason, v, ang):
    self.state = CLEAR
    self.clear_left = CLEAR_FRAMES
    self.in_s = 0.0
    self.logs.append(f"EPS boost off: reason {reason}, lever {self.lever}, {self.episode_s:.2f} s, v {v:.2f} m/s, "
                     f"angle {ang:.1f} deg, max stream gap {self.max_gap_s * 1000:.0f} ms, total {self.on_s:.2f} s")

  def commit(self, drive: bool, ready: bool = True) -> int | None:
    """This frame's boost byte: the stream byte while ON, 0xC0 while the clear is pending, else None. Not a ready DRIVE
    frame: None (panda allows only 0x00 there); an ON boost leaves (the firmware drops it on disengage by itself, and the
    clear goes out on the next ready DRIVE frame)."""
    if self.state == ON and not drive:
      self._leave(NOT_STEERING, self.last_v, self.last_ang)
    if not (drive and ready):
      return None
    if self.state == ON:
      return self.stream_byte
    if self.state == CLEAR:
      return BOOST_OFF
    return None

  def note_sent(self, drive: bool, b3: int) -> None:
    """The byte 3 that actually went out: counts the clear, the stream gap, and what the EPS's REQ should now show."""
    if drive and is_boost_byte(b3):
      self.last_c_sent = b3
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
    elif self.state == CLEAR and drive and b3 == BOOST_OFF:
      self.clear_left -= 1
      if self.clear_left <= 0:
        self.state = IDLE
        self.in_s = 0.0
        self.logs.append(f"EPS boost cleared: {CLEAR_FRAMES} x 0xC0 sent")

  def eps_reset(self) -> None:
    """An EPS reset clears the firmware's request: REQ is 0 again until the next 0xC frame."""
    self.last_c_sent = None


# --- mode 9 (BOOST view) monitor ---

REQ_MISMATCH_S = 0.05       # REQ != what we send for this long (0x6A5 ~4 ms, the EPS takes the frame within ~2 ms)
REQ_NO_EFF_S = 0.025        # REQ != 0 and EFF == 0 for more than this: a firmware gate is blocking (debounce in ~24 ms)
ALERT_LOG_GAP_S = 1.0       # per alert, while it persists


class Mode9Monitor:
  """Checks every mode-9 0x6A5 frame (spec section 5 alerts) and queues carlog lines on `logs`, errors on `errors`:
    - REQ != what we are sending (the low bits of the last 0xC byte that went out; 0 before any) for REQ_MISMATCH_S:
      the frame is not arriving
    - REQ != 0 and EFF == 0 for more than REQ_NO_EFF_S (0x6A5 frame times): a firmware gate is blocking
    - MULT == 3 (x2 applied) while we are not sending 0xC2 / 0xC3: `stop` is set (the caller stops the boost at once and
      keeps it off for the drive) and an error line is queued
  Only frames whose tag shows mode 9 count; anything else resets the timers."""
  def __init__(self):
    self.req_bad_since = None   # t_ns of the first frame with REQ != expected
    self.req_reported = False
    self.no_eff_since = None    # t_ns of the first frame with REQ != 0 and EFF == 0
    self.no_eff_reported = False
    self.last_log = {}          # alert -> t_ns of its last log line
    self.stop = ""
    self.counts = {"req_mismatch": 0, "req_no_eff": 0, "mult3": 0}
    self.logs: list[str] = []
    self.errors: list[str] = []

  def _log(self, key: str, t_ns: int, text: str) -> None:
    last = self.last_log.get(key)
    if last is None or t_ns - last >= ALERT_LOG_GAP_S * 1e9:
      self.last_log[key] = t_ns
      self.logs.append(text)

  def frame(self, t_ns: int, dat: bytes, last_c_sent: int | None) -> None:
    b7 = dat[7]
    mode = (b7 & 7) | ((b7 >> 7) & 1) << 3
    if mode != 9:
      self.req_bad_since = self.no_eff_since = None
      self.no_eff_reported = False
      return
    req, eff, mult = dat[0], dat[1], dat[3]
    sent = 0 if last_c_sent is None else last_c_sent & 0x3
    if req != sent:
      if self.req_bad_since is None:
        self.req_bad_since = t_ns
        self.req_reported = False
      elif t_ns - self.req_bad_since >= REQ_MISMATCH_S * 1e9:
        if not self.req_reported:
          self.req_reported = True
          self.counts["req_mismatch"] += 1
        self._log("req", t_ns, f"EPS mode9 ALERT req mismatch: EPS REQ {req} != sent {sent} (last 0xC byte "
                               f"{'none' if last_c_sent is None else f'0x{last_c_sent:02X}'}) for "
                               f"{(t_ns - self.req_bad_since) / 1e6:.0f} ms: the 0xE4 frame is not arriving")
    else:
      self.req_bad_since = None
    if req != 0 and eff == 0:
      if self.no_eff_since is None:
        self.no_eff_since = t_ns
      elif t_ns - self.no_eff_since > REQ_NO_EFF_S * 1e9 and not self.no_eff_reported:
        self.no_eff_reported = True
        self.counts["req_no_eff"] += 1
        self._log("eff", t_ns, f"EPS mode9 ALERT req {req} but eff 0 for {(t_ns - self.no_eff_since) / 1e6:.0f} ms: "
                               f"a firmware gate is blocking (state 0x{dat[2]:02X}, derate {int.from_bytes(dat[4:6], 'big', signed=True)})")
    else:
      self.no_eff_since = None
      self.no_eff_reported = False
    if mult == 3 and not (last_c_sent is not None and last_c_sent & 0x2):
      self.counts["mult3"] += 1
      if not self.stop:
        self.stop = "mode9 MULT == 3 (x2 applied) without 0xC2/0xC3"
        self.errors.append(f"EPS mode9 ALERT MULT 3 (x2 applied) while sending "
                           f"{'none' if last_c_sent is None else f'0x{last_c_sent:02X}'}: boost stopped (0xC0), report this")
