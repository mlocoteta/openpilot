"""T2F Accord EPS, fork side of V15 (2026-12-14). Spec: the V15 brief (Botty, #comma-driving 2026-12-14) and the desktop's
analysis-2017accord reports/2026-12-14-r76-77-stalls-v15.md (sections 4b and "Fork-side logging to add").

V15-CHOPSRC = V14-NOSTALL + 0x6A5 telemetry modes 10 / 11 only (0xE4 byte 3 0xBA / 0xBB). No control change, no build-ID
byte, no 0-speed edit in the EPS. Everything here is openpilot side:

  EpsSilenceWatch  (carstate) 0x6A2 and 0x6A4 both absent for more than SILENT_S while the rest of the car bus is alive:
                   one carlog error with time, speed, wheel angle, lateral state and the last 0x6A5, steerFaultTemporary
                   (lateral off cleanly, the alert names it), a reminder line every SILENT_REMIND_S, a line when the EPS
                   comes back. TeleSelect re-selects the drive's mode on the return (route 76: the EPS went silent for
                   13.5 min at 29 m/s and the reset watch never fired, because it only counts frames that come back).
  DiagWatch        (interface.update, raw CAN) every UDS / diagnostic frame (29-bit 0x18DA / 0x18DB, 11-bit 0x700-0x7FF):
                   who sent it. src < 128 = received from the car (an external tester), src >= 128 and not the forwarded
                   copy of a received frame = transmitted by this device (pandad's tx echo; on the device only card
                   publishes sendcan). Route 76: the 25-ECU 0x22 F181 scan at ~06:01Z came in on bus 0 (src 0, forwarded
                   as src 130), with no sendcan frame and no tx echo, and opens with a functional 0x18DBEFF1 3E 00 that
                   openpilot never sends: it was not this comma. This only logs; it never sends or blocks anything.
  StuckBackoff     (carcontroller, before the step walk) |wheel| > STUCK_ANGLE_DEG, v < STUCK_SPEED, an outward effort
                   (target beyond the wheel, same side) and the wheel not moving toward the target (< STUCK_RATE_DEG_S)
                   for STUCK_S: the outward effort ceiling walks down to 0 over RAMP_S; still stuck HANDBACK_S at 0 ->
                   hand back (STANDBY + steerFaultTemporary for HANDBACK_HOLD_S, the re-engage restarts from the wheel).
                   Inward (unwinding) effort is never limited. Desktop section 4b numbers: < 5 deg/s, > 0.3 s, > 80 deg,
                   < 8 m/s.
  ArmDrop          (carcontroller) the 0x6A5 arm bit (B7 bit 3; on V14 / V15 the P64 fault pin) in >= ARM_DROP_FRAMES
                   frames within ARM_DROP_WINDOW_S while steering below ARM_DROP_MAX_SPEED: drop the request for
                   ARM_DROP_S, same hand-back path. Every reset on record ended >= 0.8 s of dense pin chatter.
  ChopRecovery     (carcontroller, 2026-12-15) around ArmDrop's pause: the arm window ends now (no re-trip on the old
                   burst's tail), a ramp-in of the trajectory rate on the first engagement after it, and a longer pause
                   for a repeat trip within 2 s (1 -> 2 -> 3 s, back to 1 s after 5 s). /data/t2f_tune.json chop_*.
  EngageLog        each engage rise (wheel, desired, speed) and fall (duration, reason).
  CapLog           the stall guard's 3 deg effort cap: each episode (requested vs sent effort), plus a count every 30 s.
  Byte3Log         the 0xE4 byte-3 selector: the first frame of each value, then counts every 30 s (the raw byte is in
                   the rlog CAN on every frame).
  Mode10Monitor    modes 10 / 11: the V15 build check (build_is_v15 once >= 50 engaged non-zero mode-10 frames), P64
                   onsets with the current at onset, and a summary every 30 s.

Flag files (read once a second, starpilot/car/honda/modified_eps.py): STUCK_FLAG and ARM_DROP_FLAG "0" = off (on by
default); ZERO_SPEED_FLAG "1" = on (off by default: there is no 0-speed firmware yet).
"""
import math
from collections import deque

from opendbc.car import DT_CTRL
from opendbc.car.carlog import carlog
from opendbc.car.honda.meps.telemetry import MODE_NAMES as TELE_MODE_NAMES, TAG_STALE_S, TELE_GUARD, tag_mode as tele_tag_mode

STUCK_FLAG = "/data/HondaEpsStuckBackoff"   # "0" = off
ARM_DROP_FLAG = "/data/HondaEpsArmDrop"      # "0" = off
ZERO_SPEED_FLAG = "/data/HondaEpsZeroSpeed"  # "1" = on: steer down to 0 (no Min Steer Speed gate, no 3 mph HUD gate)

LOG_EVERY_S = 30.0

# ---------------------------------------------------------------- EPS silence
SILENT_S = 1.0
SILENT_REMIND_S = 30.0
BUS_ALIVE_S = 0.2          # the rest of the car bus counts as alive if STEERING_SENSORS arrived within this
EPS_MSGS = ("EPS_LINEAR_ANGLE", "EPS_CAL_STATUS")   # 0x6A2, 0x6A4 (the desktop's "0x18E" is not in this car's DBC)
BUS_MSG = "STEERING_SENSORS"
SILENT_TEXT = "EPS stopped talking: steering is off"


def _ts(cp, msg: str) -> int:
  try:
    sigs = cp.ts_nanos[msg]
  except (KeyError, TypeError):
    return 0
  try:
    return int(max(sigs.values())) if hasattr(sigs, "values") else 0
  except ValueError:
    return 0


class EpsSilenceWatch:
  """carstate, every update. silent: the EPS-owned frames have been missing more than SILENT_S while the car bus is up."""
  def __init__(self, enabled: bool):
    self.enabled = enabled
    self.seen = False
    self.silent = False
    self.since_s = 0.0           # time since the last EPS frame
    self.bus_since_s = 1e9       # time since the last STEERING_SENSORS frame
    self.last_eps_ts = {m: 0 for m in EPS_MSGS}
    self.last_bus_ts = 0
    self.remind_s = 0.0
    self.events = 0
    self.returns = 0             # EPS came back after a silence (TeleSelect re-selects)
    self.silent_s = 0.0          # length of the current / last silence

  def update(self, cp, v_ego: float, wheel_deg: float, lat_active: bool, last_6a5: bytes | None,
             reset_count: int | None = None, dt: float = DT_CTRL) -> bool:
    if not self.enabled:
      return False
    new_eps = False
    for m in EPS_MSGS:
      t = _ts(cp, m)
      if t and t != self.last_eps_ts[m]:
        self.last_eps_ts[m] = t
        new_eps = True
    tb = _ts(cp, BUS_MSG)
    if tb and tb != self.last_bus_ts:
      self.last_bus_ts = tb
      self.bus_since_s = 0.0
    else:
      self.bus_since_s += dt
    if new_eps:
      if self.silent:
        self.returns += 1
        carlog.warning(f"EPS frames back after {self.silent_s:.1f} s silent (#{self.events}): v_ego {v_ego:.1f} m/s, wheel "
                       f"{wheel_deg:.1f} deg, resets {reset_count if reset_count is not None else '?'}: re-selecting telemetry")
      self.seen = True
      self.silent = False
      self.since_s = 0.0
      return False
    if not self.seen:
      return False
    self.since_s += dt
    bus_alive = self.bus_since_s <= BUS_ALIVE_S + 1e-9
    if not self.silent:
      if self.since_s > SILENT_S - 1e-9 and bus_alive:
        self.silent = True
        self.events += 1
        self.silent_s = self.since_s
        self.remind_s = 0.0
        carlog.error(f"EPS silent #{self.events}: no 0x6A2 / 0x6A4 for {self.since_s:.2f} s while the car bus is up; "
                     f"v_ego {v_ego:.1f} m/s, wheel {wheel_deg:.1f} deg, lateral {'on' if lat_active else 'off'}, last 0x6A5 "
                     f"{describe_6a5(last_6a5)}, resets {reset_count if reset_count is not None else '?'}: lateral off")
    else:
      self.silent_s = self.since_s
      self.remind_s += dt
      if self.remind_s >= SILENT_REMIND_S - 1e-6:
        self.remind_s = 0.0
        carlog.error(f"EPS still silent: {self.silent_s:.0f} s, v_ego {v_ego:.1f} m/s, car bus {'up' if bus_alive else 'down'}")
    return self.silent


def describe_6a5(dat: bytes | None) -> str:
  if dat is None or len(dat) != 8:
    return "none"
  b7 = dat[7]
  mode = (b7 & 7) | ((b7 >> 7) & 1) << 3
  return f"{bytes(dat).hex()} (mode {mode}, arm {(b7 >> 3) & 1}, engage {(b7 >> 4) & 1})"


# ---------------------------------------------------------------- diagnostic traffic
DIAG_QUIET_S = 5.0          # a burst ends after this long without a diagnostic frame
FORWARD_MATCH_NS = 20_000_000


def is_diag(addr: int) -> bool:
  return (0x18DA0000 <= addr <= 0x18DBFFFF) or (0x700 <= addr <= 0x7FF)


class DiagWatch:
  """interface.update, every card cycle, the raw CAN batch. Log only."""
  def __init__(self, enabled: bool):
    self.enabled = enabled
    self.recent_rx: dict[tuple[int, bytes], int] = {}
    self.burst = None            # dict while a burst is open
    self.bursts = 0
    self.last_ns = 0

  def scan(self, can_packets) -> None:
    if not self.enabled:
      return
    for t_ns, frames in can_packets:
      for f in frames:
        a = f[0] if isinstance(f, tuple) else f.address
        if not ((0x18DA0000 <= a <= 0x18DBFFFF) or (0x700 <= a <= 0x7FF)):
          continue
        dat = bytes(f[1] if isinstance(f, tuple) else f.dat)
        src = f[2] if isinstance(f, tuple) else f.src
        self._frame(int(t_ns), a, dat, int(src))
    if self.burst is not None and self.last_ns and can_packets:
      t_last = int(can_packets[-1][0])
      if t_last - self.last_ns > DIAG_QUIET_S * 1e9:
        self._close()

  def _frame(self, t_ns: int, addr: int, dat: bytes, src: int) -> None:
    if src < 128:
      origin = "external"
      self.recent_rx[(addr, dat)] = t_ns
      if len(self.recent_rx) > 256:
        self.recent_rx = {k: v for k, v in self.recent_rx.items() if t_ns - v < FORWARD_MATCH_NS}
    else:
      rx = self.recent_rx.get((addr, dat))
      if rx is not None and 0 <= t_ns - rx < FORWARD_MATCH_NS:
        return                   # panda's forward of a frame received on the other bus
      origin = "this device"
    if self.burst is not None and self.last_ns and t_ns - self.last_ns > DIAG_QUIET_S * 1e9:
      self._close()
    self.last_ns = t_ns
    request = (addr & 0xFF) == 0xF1 if addr > 0x7FF else (addr & 0x8) == 0
    if self.burst is None:
      self.bursts += 1
      self.burst = dict(t0=t_ns, frames=0, requests=0, targets=set(), origins=set(), buses=set(), first=None)
      who = ("an external tester on the car bus (not sent by this device)" if origin == "external" else
             "this device (pandad tx echo; card is the only sendcan publisher)")
      carlog.error(f"UDS/diag traffic #{self.bursts} from {who}: first {addr:#x} [{dat.hex()}] bus {src & 0x7F}"
                   f"{' (tx)' if src >= 128 else ''}")
    b = self.burst
    b["frames"] += 1
    b["origins"].add(origin)
    b["buses"].add(src)
    if request:
      b["requests"] += 1
      b["targets"].add((addr >> 8) & 0xFF if addr > 0x7FF else addr)

  def _close(self) -> None:
    b = self.burst
    self.burst = None
    if b is None:
      return
    dur = (self.last_ns - b["t0"]) / 1e9
    carlog.error(f"UDS/diag traffic #{self.bursts} ended: {b['frames']} frames, {b['requests']} requests to "
                 f"{len(b['targets'])} ECUs over {dur:.1f} s, from {' + '.join(sorted(b['origins']))}, srcs "
                 f"{sorted(b['buses'])}")


# ---------------------------------------------------------------- stuck wheel back-off
STUCK_ANGLE_DEG = 80.0
STUCK_SPEED = 8.0           # m/s
STUCK_RATE_DEG_S = 5.0      # wheel rate toward the target below this = not moving
STUCK_EFFORT_DEG = 1.0      # an outward effort smaller than this does not count
STUCK_S = 0.3
RAMP_S = 0.5                # outward effort ceiling walk down to 0
HANDBACK_S = 1.0            # still stuck this long at a 0 ceiling -> hand back
HANDBACK_HOLD_S = 1.0       # request dropped at least this long
RELEASE_RATE_DEG_S = 10.0   # the wheel moving toward the target this fast frees it
RELEASE_DEG_S = 30.0        # ceiling rise after release
RELEASE_DONE_DEG = 60.0
RATE_WINDOW = 10            # frames: the wheel's own rate over 0.1 s (0x6A2 / 0x156 angle), next to the sensor's rate signal


class StuckBackoff:
  def __init__(self):
    self.wheel_hist: deque[float] = deque(maxlen=RATE_WINDOW + 1)
    self.stuck_s = 0.0
    self.active = False
    self.releasing = False
    self.ceiling = math.inf
    self.ramp_from = 0.0
    self.ramp_s = 0.0
    self.zero_s = 0.0
    self.handback_frames = 0    # > 0: request dropped for this many more frames
    self.episodes = 0
    self.handbacks = 0
    self.limited = False
    self.logs: list[str] = []

  @property
  def handback(self) -> bool:
    return self.handback_frames > 0

  def tick(self) -> None:
    """Every frame, steering or not: the hand-back hold runs down."""
    if self.handback_frames > 0:
      self.handback_frames -= 1
      if self.handback_frames == 0:
        self.logs.append("EPS stuck back-off: hand-back hold over, lateral may re-engage (restarts from the wheel)")

  def reset(self) -> None:
    hb, eps, hbs, logs = self.handback_frames, self.episodes, self.handbacks, self.logs
    if self.active:
      logs.append("EPS stuck back-off off: not steering")
    self.__init__()
    self.handback_frames, self.episodes, self.handbacks, self.logs = hb, eps, hbs, logs

  def step(self, target_deg: float, wheel_deg: float, wheel_rate: float, v_ego: float, dt: float = DT_CTRL) -> float:
    """One steering frame: the target with its outward effort bounded. Sets `handback` when it gives up."""
    e = float(target_deg) - float(wheel_deg)
    side = math.copysign(1.0, wheel_deg) if wheel_deg != 0.0 else 0.0
    outward = side != 0.0 and e * side > STUCK_EFFORT_DEG
    self.wheel_hist.append(float(wheel_deg))
    sgn = math.copysign(1.0, e) if e != 0.0 else 0.0
    toward = float(wheel_rate) * sgn
    if len(self.wheel_hist) > RATE_WINDOW:
      # the wheel's own motion: the rate signal alone can read 0 while the wheel moves (or lag it)
      toward = max(toward, (self.wheel_hist[-1] - self.wheel_hist[0]) / (RATE_WINDOW * dt) * sgn)
    in_region = abs(wheel_deg) > STUCK_ANGLE_DEG and v_ego < STUCK_SPEED
    stuck_now = in_region and outward and toward < STUCK_RATE_DEG_S
    self.stuck_s = self.stuck_s + dt if stuck_now else 0.0
    if not self.active:
      if self.stuck_s < STUCK_S - 1e-9:
        self.limited = False
        return float(target_deg)
      self.active, self.releasing = True, False
      self.episodes += 1
      self.ramp_from, self.ramp_s, self.zero_s = abs(e), 0.0, 0.0
      self.ceiling = abs(e)
      self.logs.append(f"EPS stuck back-off on #{self.episodes}: wheel {wheel_deg:.1f} deg, rate {wheel_rate:.1f} deg/s, "
                       f"effort {e:.1f} deg, v_ego {v_ego:.1f} m/s")
    freed = (not in_region) or (not outward) or toward >= RELEASE_RATE_DEG_S
    if not self.releasing:
      if freed:
        self.releasing = True
      else:
        self.ramp_s += dt
        x = min(1.0, self.ramp_s / RAMP_S)
        self.ceiling = self.ramp_from * (1.0 - x)
        if x >= 1.0:
          self.zero_s += dt
          if self.zero_s >= HANDBACK_S - 1e-9:
            self.handbacks += 1
            self.handback_frames = round(HANDBACK_HOLD_S / DT_CTRL)
            self.logs.append(f"EPS stuck back-off hand-back #{self.handbacks}: still stuck {self.zero_s:.2f} s at 0 effort, "
                             f"wheel {wheel_deg:.1f} deg, v_ego {v_ego:.1f} m/s: request dropped {HANDBACK_HOLD_S:.1f} s")
            self.active = False
            self.reset()
            self.limited = False
            return float(target_deg)
    if self.releasing:
      if stuck_now:
        self.releasing = False
        self.ramp_from, self.ramp_s, self.zero_s = min(self.ceiling, abs(e)), 0.0, 0.0
      else:
        self.ceiling += RELEASE_DEG_S * dt
        if self.ceiling >= RELEASE_DONE_DEG:
          self.logs.append(f"EPS stuck back-off off: released, wheel {wheel_deg:.1f} deg, v_ego {v_ego:.1f} m/s")
          self.active = self.releasing = False
          self.ceiling = math.inf
          self.limited = False
          return float(target_deg)
    self.limited = outward and abs(e) > self.ceiling
    if not self.limited:
      return float(target_deg)
    return float(wheel_deg) + math.copysign(self.ceiling, e)


# ---------------------------------------------------------------- arm drop
ARM_DROP_FRAMES = 3
ARM_DROP_WINDOW_S = 0.1
ARM_DROP_S = 1.0
ARM_DROP_MAX_SPEED = 12.0   # m/s: today's gate (chop_enable off). With chop on, ChopRecovery.max_speed: chop_max_speed (25)


class ArmDrop:
  def __init__(self):
    self.times: deque[int] = deque()
    self.drop_frames = 0
    self.drops = 0
    self.now_ns = 0             # newest 0x6A5 frame seen (any kind)
    self.stale_skips = 0        # fresh window: trips today's rule would have made on stale frames
    self.old_times: deque[int] = deque()   # fresh window only: today's window, for the skipped-trip log
    self.logs: list[str] = []

  @property
  def dropping(self) -> bool:
    return self.drop_frames > 0

  def step(self, batch, tag_ok: bool, steering: bool, v_ego: float, wheel_deg: float, dt: float = DT_CTRL,
           drop_s: float = ARM_DROP_S, fresh: bool = False, max_speed: float = ARM_DROP_MAX_SPEED) -> bool:
    """Every frame with this update's 0x6A5 batch [(t_ns, 8 bytes)]. True while the request is dropped.
    drop_s: the pause a trip this frame starts (ChopRecovery's escalation; ARM_DROP_S = today).
    max_speed: no trip at or above it (ChopRecovery.max_speed: chop_max_speed with chop on, ARM_DROP_MAX_SPEED = today;
    route 7e had hands-off P64 bursts at 12-18.5 m/s on gentle curves that the 12 m/s gate let run for 1.5 s).
    fresh (ChopRecovery, 2026-12-15): the 100 ms window ends at the newest 0x6A5 frame of any kind (now), not at the newest
    arm frame. Today's rule keeps the tail of a trip's own burst (the arm frames that arrive after the trip clears the
    window) for the whole pause, so the first steering frame after it re-trips on 0.9 s old frames: route 7d's three
    "re-trips 0.01 s after the pause" (75.63, 125.13, 160.72 s) had no arm frame after the first burst."""
    if self.drop_frames > 0:
      self.drop_frames -= 1
      if self.drop_frames == 0:
        self.logs.append("EPS arm drop over: lateral may re-engage (restarts from the wheel)")
    if not tag_ok:
      self.times.clear()
      self.old_times.clear()
      return self.dropping
    for t, dat in batch:
      self.now_ns = max(self.now_ns, int(t))
      if dat[7] & 0x08:
        self.times.append(int(t))
        if fresh:
          self.old_times.append(int(t))
    win = ARM_DROP_WINDOW_S * 1e9
    for q in ((self.times, self.old_times) if fresh else (self.times,)):
      if q:
        newest = q[-1]
        while q and newest - q[0] > win:
          q.popleft()
    if fresh:
      while self.times and self.now_ns - self.times[0] > win:
        self.times.popleft()
    else:
      self.old_times.clear()
    can_trip = steering and not self.dropping and v_ego < max_speed
    if fresh and can_trip and len(self.times) < ARM_DROP_FRAMES <= len(self.old_times):
      # today's rule (window ending at the newest arm frame) would have tripped here on frames older than 100 ms
      self.stale_skips += 1
      age = (self.now_ns - self.old_times[-1]) / 1e9
      if self.stale_skips <= 20 or self.stale_skips % 100 == 0:
        self.logs.append(f"EPS arm drop skipped #{self.stale_skips}: {len(self.old_times)} arm frames, newest {age:.2f} s old "
                         f"(stale burst), wheel {wheel_deg:.1f} deg, v_ego {v_ego:.1f} m/s")
      self.old_times.clear()
    if can_trip and len(self.times) >= ARM_DROP_FRAMES:
      self.drops += 1
      self.drop_frames = max(1, round(drop_s / DT_CTRL))
      self.logs.append(f"EPS arm drop #{self.drops}: arm in {len(self.times)} 0x6A5 frames within "
                       f"{ARM_DROP_WINDOW_S * 1000:.0f} ms, wheel {wheel_deg:.1f} deg, v_ego {v_ego:.1f} m/s: request dropped "
                       f"{drop_s:.1f} s")
      self.times.clear()
      self.old_times.clear()
    return self.dropping


# ---------------------------------------------------------------- chop recovery (2026-12-15)
class ChopRecovery:
  """Mat's "chop recovery" (route 7d: 24 P64 onsets / 10 arm drops, hands-off in slow tight turns). Wraps ArmDrop's pause:
    - fresh window: ArmDrop's 100 ms window ends now, so a pause never ends in a re-trip on the old burst's tail
    - ramp-in: on the first engagement after a pause, the sender's trajectory rate / accel limit is at most
      chop_ramp_start_frac of normal, rising linearly to full over chop_ramp_s (the sender still starts at the measured
      wheel and its own engage ramp / effort fade still apply: whichever is tighter binds)
    - escalation: a trip within chop_escalate_window_s of the previous pause's end pauses chop_escalate_factor x longer
      (1 -> 2 -> 3 s, capped at chop_escalate_max_s); chop_escalate_reset_s after a pause with no trip -> back to 1 s
  Settings: /data/t2f_tune.json chop_* (angle_cap_guard.FORK_DEFAULTS), on with no file; {"chop_enable": false} = today.
  Per frame: drop_s(cfg) / fresh(cfg) into ArmDrop.step, then after(cfg, dropping, drops, ...); frac(cfg, active_frames)
  before the sender, engaged(cfg, ...) after it."""
  def __init__(self):
    self.frame = 0
    self.level = 0
    self.last_end = None        # frame the last pause ended
    self.was_dropping = False
    self.drops_seen = 0
    self.pause_s = ARM_DROP_S   # the pause in progress / last started
    self.ramp_pending = False
    self.ramp_frames = 0
    self.ramp_bound = 0
    self.recoveries = 0
    self.escalations = 0
    self.logs: list[str] = []

  @staticmethod
  def _len(cfg: dict, level: int) -> float:
    return min(ARM_DROP_S * cfg["chop_escalate_factor"] ** level, max(ARM_DROP_S, cfg["chop_escalate_max_s"]))

  def _since(self) -> float | None:
    return None if self.last_end is None else (self.frame - self.last_end) * DT_CTRL

  def _next_level(self, cfg: dict) -> int:
    if not (cfg["chop_enable"] and cfg["chop_escalate_enable"]):
      return 0
    since = self._since()
    if since is None or since >= cfg["chop_escalate_reset_s"] - 1e-9:
      return 0
    if since <= cfg["chop_escalate_window_s"] + 1e-9:
      return self.level + 1 if self._len(cfg, self.level + 1) > self._len(cfg, self.level) + 1e-9 else self.level
    return self.level

  def drop_s(self, cfg: dict) -> float:
    """The pause a trip this frame would start."""
    return self._len(cfg, self._next_level(cfg)) if cfg["chop_enable"] and cfg["chop_escalate_enable"] else ARM_DROP_S

  @staticmethod
  def fresh(cfg: dict) -> bool:
    return bool(cfg["chop_enable"] and cfg["chop_fresh_window"])

  @staticmethod
  def max_speed(cfg: dict) -> float:
    """ArmDrop's speed gate: chop_max_speed with chop on (2026-12-15 late, route 7e), today's 12 m/s with chop off."""
    return float(cfg["chop_max_speed"]) if cfg["chop_enable"] else ARM_DROP_MAX_SPEED

  def after(self, cfg: dict, dropping: bool, drops: int, wheel_deg: float, v_ego: float) -> None:
    """Every frame after ArmDrop.step (same frame count as drop_s before it)."""
    if drops > self.drops_seen:
      self.drops_seen = drops
      since, lvl = self._since(), self._next_level(cfg)
      self.pause_s = self._len(cfg, lvl) if cfg["chop_enable"] and cfg["chop_escalate_enable"] else ARM_DROP_S
      if lvl > self.level:
        self.escalations += 1
        self.logs.append(f"EPS chop escalate #{self.escalations}: trip {since:.2f} s after the last pause, pause "
                         f"{self.pause_s:.1f} s (level {lvl}), wheel {wheel_deg:.1f} deg, v_ego {v_ego:.1f} m/s")
      self.level = lvl
      self.ramp_pending = False
    if self.was_dropping and not dropping:
      self.last_end = self.frame
      self.recoveries += 1
      self.ramp_pending = bool(cfg["chop_enable"] and cfg["chop_ramp_enable"])
      self.ramp_frames = self.ramp_bound = 0
      if cfg["chop_enable"]:
        self.logs.append(f"EPS chop recovery #{self.recoveries}: pause {self.pause_s:.1f} s over (level {self.level}), ramp-in "
                         + (f"armed: {cfg['chop_ramp_start_frac']:.2f} -> 1 over {cfg['chop_ramp_s']:.2f} s"
                            if self.ramp_pending else "off") + f", wheel {wheel_deg:.1f} deg, v_ego {v_ego:.1f} m/s")
    self.was_dropping = dropping
    since = self._since()
    if (self.level > 0 and not dropping and since is not None and
        since >= cfg["chop_escalate_reset_s"] - 1e-9):
      self.logs.append(f"EPS chop escalation reset: {since:.1f} s without a trip, next pause {ARM_DROP_S:.1f} s")
      self.level = 0
    self.frame += 1

  def frac(self, cfg: dict, active_frames: int) -> float:
    """The ramp-in limit (fraction of the normal trajectory rate) for this frame's sender update; 1 = no limit."""
    if not (self.ramp_pending and cfg["chop_enable"] and cfg["chop_ramp_enable"]):
      return 1.0
    x = min(1.0, active_frames * DT_CTRL / max(cfg["chop_ramp_s"], DT_CTRL))
    s = cfg["chop_ramp_start_frac"]
    return s + (1.0 - s) * x

  def engaged(self, cfg: dict, sent: bool, active_frames: int, bound: bool, wheel_deg: float, v_ego: float) -> None:
    """After the sender: ramp-in progress (active_frames = frames sent in this engagement, this one included)."""
    if not self.ramp_pending:
      return
    if not (cfg["chop_enable"] and cfg["chop_ramp_enable"]):
      self.ramp_pending = False
      return
    if not sent:
      return
    if active_frames == 1:
      self.ramp_frames = self.ramp_bound = 0
      since = self._since()
      self.logs.append(f"EPS chop ramp-in on: engage {since if since is not None else 0.0:.2f} s after the pause, wheel "
                       f"{wheel_deg:.1f} deg, v_ego {v_ego:.1f} m/s")
    self.ramp_frames += 1
    self.ramp_bound += int(bound)
    if active_frames * DT_CTRL >= cfg["chop_ramp_s"] - 1e-9:
      self.ramp_pending = False
      self.logs.append(f"EPS chop ramp-in done: {self.ramp_frames * DT_CTRL:.2f} s, the ramp-in limit bound on "
                       f"{self.ramp_bound} frames (the rest: the engage ramp was tighter)")


# ---------------------------------------------------------------- override re-engage hysteresis (2026-12-15)
REARM_LOOKBACK_S = 0.1      # the torque window before a drop that decides whether it was a driver override
REARM_REASONS = {"EPS status 2": "status2", "override release restart": "override"}


class RearmHold:
  """Mat's handoff "override re-engage hysteresis" (route 7c: 62 of 109 disengagements were EPS status 2 with |tq| 103-137,
  re-engaged ~40 ms later and dropped again 0.2 s later while the driver still held the wheel). After a disengagement whose
  reason is EPS status 2 or the override release restart, with |steeringTorque| >= rearm_trigger_tq at any point in the
  REARM_LOOKBACK_S before it, lateral is not requested again until |steeringTorque| < rearm_tq continuously for
  rearm_hold_s (and every other re-engage condition holds: this only adds a gate). A status-2 drop with low torque keeps
  today's behaviour. Settings: /data/t2f_tune.json rearm_* (angle_cap_guard.FORK_DEFAULTS), on with no file.
  Per frame: observe(tq) first, gate(cfg, tq) -> True while it holds the request off, then drop(...) on a disengage."""
  def __init__(self):
    self.tq: deque[float] = deque(maxlen=round(REARM_LOOKBACK_S / DT_CTRL))
    self.holding = False
    self.held_s = 0.0
    self.quiet_s = 0.0
    self.peak = 0.0
    self.low = math.inf
    self.holds = 0
    self.logs: list[str] = []

  def observe(self, tq: float) -> None:
    self.tq.append(abs(float(tq)))

  def gate(self, cfg: dict, tq: float) -> bool:
    if not self.holding:
      return False
    if not cfg["rearm_enable"]:
      self._release("rearm_enable off")
      return False
    a = abs(float(tq))
    self.held_s += DT_CTRL
    self.peak, self.low = max(self.peak, a), min(self.low, a)
    self.quiet_s = self.quiet_s + DT_CTRL if a < cfg["rearm_tq"] else 0.0
    if self.quiet_s >= cfg["rearm_hold_s"] - 1e-9:
      self._release("")
      return False
    return True

  def _release(self, why: str) -> None:
    self.holding = False
    low = self.low if math.isfinite(self.low) else 0.0
    self.logs.append(f"EPS rearm hold off: {self.held_s:.2f} s, peak tq {self.peak:.0f}, min tq {low:.0f}" +
                     (f" ({why})" if why else ""))

  def drop(self, cfg: dict, reason: str, wheel_deg: float, v_ego: float) -> bool:
    """A disengagement this frame with `reason` (EngageLog's text). True when it starts a hold."""
    kind = REARM_REASONS.get(reason)
    if kind is None or not cfg["rearm_enable"] or self.holding:
      return False
    peak = max(self.tq) if self.tq else 0.0
    if peak < cfg["rearm_trigger_tq"]:
      return False
    self.holding = True
    self.holds += 1
    self.held_s = self.quiet_s = 0.0
    self.peak, self.low = peak, math.inf
    self.logs.append(f"EPS rearm hold on: reason {kind}, tq {peak:.0f}, wheel {wheel_deg:.1f} deg, v_ego {v_ego:.1f} m/s")
    return True


# ---------------------------------------------------------------- settle before re-engage (2026-12-15 late)
class SettleGate:
  """Route 7e: twice lateral re-engaged 0.08 s after an arm-drop pause while the driver was turning the wheel fast
  (~150-260 deg/s, |tq| 106-118), and the EPS went to status 2 0.2-0.3 s later. After an arm-drop pause or a rearm hold
  ends, lateral is not requested again until |steeringRateDeg| < settle_rate and |steeringTorque| < settle_tq have held
  together for settle_s (counted through the pause too, so a wheel that was already quiet re-engages at once). Only adds a gate. Settings: /data/t2f_tune.json settle_* (on with no file);
  {"settle_enable": false} = today. Per frame: step(cfg, rate, blocked, source) after the pause / hold gates, where
  blocked = an arm-drop pause or rearm hold holds the request off this frame and source = "chop" / "rearm".
  True while it holds the request off."""
  def __init__(self):
    self.quiet_s = 0.0
    self.prev_source = ""
    self.pending = ""         # the gate that just ended ("chop" / "rearm"), until the wheel has settled
    self.holding = False      # the current pending gate has held at least one frame
    self.held_s = 0.0
    self.peak = 0.0
    self.holds = 0
    self.logs: list[str] = []

  def _release(self, why: str) -> None:
    if self.holding:
      self.logs.append(f"EPS settle hold off: {self.held_s:.2f} s after the {self.pending}, peak wheel rate {self.peak:.0f} deg/s"
                       + (f" ({why})" if why else ""))
    self.pending, self.holding = "", False

  def step(self, cfg: dict, rate: float, blocked: bool, source: str, wheel_deg: float = 0.0, v_ego: float = 0.0,
           tq: float = 0.0) -> bool:
    a = abs(float(rate))
    quiet = a < cfg["settle_rate"] and abs(float(tq)) < cfg["settle_tq"]
    self.quiet_s = self.quiet_s + DT_CTRL if quiet else 0.0
    if blocked:
      if self.pending:
        self._release(f"{source} again")
      self.prev_source = source
      return False
    if self.prev_source:
      self.pending, self.prev_source = self.prev_source, ""
      self.holding, self.held_s, self.peak = False, 0.0, 0.0
    if not self.pending:
      return False
    if not cfg["settle_enable"]:
      self._release("settle_enable off")
      return False
    if self.quiet_s >= cfg["settle_s"] - 1e-9:
      self._release("")
      return False
    if not self.holding:
      self.holding = True
      self.holds += 1
      self.logs.append(f"EPS settle hold on #{self.holds}: after the {self.pending}, wheel rate {rate:.0f} deg/s, tq {tq:.0f}, quiet "
                       f"{self.quiet_s:.2f} s, wheel {wheel_deg:.1f} deg, v_ego {v_ego:.1f} m/s")
    self.held_s += DT_CTRL
    self.peak = max(self.peak, a)
    return True


# ---------------------------------------------------------------- logs
SHORT_ENGAGE_S = 0.5


class EngageLog:
  def __init__(self):
    self.active = False
    self.count = 0
    self.start_frame = 0
    self.frame = 0
    self.short = 0          # engagements shorter than SHORT_ENGAGE_S, whole drive
    self.win = [0, 0, 0]    # engages, short engagements, rearm holds in the current LOG_EVERY_S window
    self.log_s = 0.0
    self.last_duration = None

  def step(self, sent: bool, wheel_deg: float, desired_deg: float, v_ego: float, reason: str) -> None:
    self.frame += 1
    self.last_duration = None
    if sent and not self.active:
      self.active = True
      self.count += 1
      self.win[0] += 1
      self.start_frame = self.frame
      carlog.warning(f"EPS engage #{self.count}: wheel {wheel_deg:.1f} deg, desired {desired_deg:.1f} deg, "
                     f"v_ego {v_ego:.1f} m/s")
    elif not sent and self.active:
      self.active = False
      dur = (self.frame - self.start_frame) * DT_CTRL
      self.last_duration = dur
      if dur < SHORT_ENGAGE_S - 1e-9:
        self.short += 1
        self.win[1] += 1
      carlog.warning(f"EPS disengage #{self.count} after {dur:.2f} s: {reason}, "
                     f"wheel {wheel_deg:.1f} deg, v_ego {v_ego:.1f} m/s")

  def note_hold(self) -> None:
    self.win[2] += 1

  def tick(self, total_holds: int, dt: float = DT_CTRL) -> None:
    """The 30 s engage summary (only when something happened in the window)."""
    self.log_s += dt
    if self.log_s >= LOG_EVERY_S - 1e-6:
      self.log_s = 0.0
      e, s, h = self.win
      if e or s or h:
        carlog.warning(f"EPS engage summary: engages {e}, rearm holds {h}, short engagements (<{SHORT_ENGAGE_S:g} s) {s}; "
                       f"drive: engages {self.count}, rearm holds {total_holds}, short {self.short}")
      self.win = [0, 0, 0]


class CapLog:
  """The stall guard's effort cap (GUARD_EFFORT_DEG = 3 deg): an episode starts when it binds."""
  def __init__(self):
    self.on = False
    self.start_frame = 0
    self.frame = 0
    self.peak_req = 0.0
    self.frames_capped = 0
    self.episodes = 0
    self.log_s = 0.0

  def step(self, limited: bool, requested_effort: float, sent_effort: float, ceiling: float, wheel_deg: float,
           v_ego: float) -> None:
    self.frame += 1
    self.log_s += DT_CTRL
    if limited:
      self.frames_capped += 1
      self.peak_req = max(self.peak_req, abs(requested_effort))
      if not self.on:
        self.on = True
        self.episodes += 1
        self.start_frame = self.frame
        self.peak_req = abs(requested_effort)
        carlog.warning(f"EPS effort cap on #{self.episodes}: requested {requested_effort:.1f} deg, sent {sent_effort:.1f} deg "
                       f"(cap {ceiling:.1f}), wheel {wheel_deg:.1f} deg, v_ego {v_ego:.1f} m/s")
    elif self.on:
      self.on = False
      carlog.warning(f"EPS effort cap off #{self.episodes}: {(self.frame - self.start_frame) * DT_CTRL:.2f} s, peak requested "
                     f"{self.peak_req:.1f} deg")
    if self.log_s >= LOG_EVERY_S - 1e-6:
      self.log_s = 0.0
      if self.frames_capped:
        carlog.warning(f"EPS effort cap: {self.frames_capped} capped frames, {self.episodes} episodes so far")
      self.frames_capped = 0


class Byte3Log:
  def __init__(self):
    self.counts: dict[int, int] = {}
    self.seen: set[int] = set()
    self.log_s = 0.0

  def step(self, b3: int, drive: bool) -> None:
    key = int(b3) | (0x100 if drive else 0)
    self.counts[key] = self.counts.get(key, 0) + 1
    if key not in self.seen:
      self.seen.add(key)
      carlog.warning(f"EPS 0xE4 byte 3 {b3:#04x} first sent on {'DRIVE' if drive else 'STANDBY'}")
    self.log_s += DT_CTRL
    if self.log_s >= LOG_EVERY_S - 1e-6:
      self.log_s = 0.0
      parts = ", ".join(f"{k & 0xFF:#04x}/{'D' if k & 0x100 else 'S'} {n}" for k, n in sorted(self.counts.items()))
      carlog.warning(f"EPS 0xE4 byte 3 counts: {parts}")
      self.counts = {}


# ---------------------------------------------------------------- modes 10 / 11
def _s16(b, i):
  return int.from_bytes(bytes(b[i:i + 2]), "big", signed=True)


def status_bits(x: int) -> dict:
  """d63b status byte: bit 7 P66 low, bit 6 P64 low (FAULT), bit 5 bridge enabled."""
  return dict(st=int(x), p64=(x >> 6) & 1, p66=(x >> 7) & 1, bridge=(x >> 5) & 1)


def decode_mode10_11(b) -> dict:
  """The desktop's reference decoder (build_v15_chopsrc_t2f.decode_frame)."""
  mode = (b[7] & 7) | ((b[7] >> 7) & 1) << 3
  out = dict(mode=mode, arm=(b[7] >> 3) & 1, engage=(b[7] >> 4) & 1)
  if mode == 10:
    out.update(iq_ref=_s16(b, 0), iq_meas=_s16(b, 2), lkas_cmd=_s16(b, 4), **status_bits(b[6]))
  elif mode == 11:
    out.update(vq=_s16(b, 1), rate_fb=_s16(b, 3), base_assist=_s16(b, 5), **status_bits(b[0]))
  return out


def build_is_v15(frames) -> bool | None:
  """frames: 8-byte 0x6A5 payloads tagged mode 10. V14 sends mode-0 content there with B1 == B5 == B6 on every frame.
  True / False, or None with fewer than 50 informative (engaged, non-zero) frames."""
  inf = [b for b in frames if (b[7] >> 4) & 1 and any(b[0:7])]
  if len(inf) < 50:
    return None
  eq = sum(1 for b in inf if b[1] == b[5] == b[6]) / len(inf)
  return eq < 0.5


BUILD_CHECK_FRAMES = 50
BUILD_CHECK_MAX = 400


class Mode10Monitor:
  def __init__(self):
    self.build_frames: list[bytes] = []
    self.build_verdict = None
    self.build_logged = False
    self.p64_prev = 0
    self.p64_onsets = 0
    self.onsets_by_mode = {10: 0, 11: 0}
    self.stats = self._fresh()
    self.log_s = 0.0
    self.logs: list[str] = []

  @staticmethod
  def _fresh() -> dict:
    return {10: dict(frames=0, p64=0, p66=0, onsets=0, iq_ref_max=0, iq_meas_max=0),
            11: dict(frames=0, p64=0, p66=0, onsets=0, vq_max=0, base_max=0)}

  def frame(self, dat: bytes, v_ego: float, wheel_deg: float) -> None:
    mode = (dat[7] & 7) | ((dat[7] >> 7) & 1) << 3
    if mode not in (10, 11):
      return
    d = decode_mode10_11(dat)
    if mode == 10 and not self.build_logged:
      if d["engage"] and any(dat[0:7]):
        self.build_frames.append(bytes(dat))
      if len(self.build_frames) >= BUILD_CHECK_FRAMES:
        v = build_is_v15(self.build_frames)
        if v is not None:
          self.build_verdict = v
          self.build_logged = True
          eq = sum(1 for b in self.build_frames if b[1] == b[5] == b[6])
          self.logs.append(f"EPS build check: {'V15-CHOPSRC' if v else 'NOT V15 (V14 mode-0 content under the mode-10 tag)'}"
                           f" from {len(self.build_frames)} engaged mode-10 frames, B1==B5==B6 in {eq}")
    s = self.stats[mode]
    s["frames"] += 1
    s["p64"] += d["p64"]
    s["p66"] += d["p66"]
    if mode == 10:
      s["iq_ref_max"] = max(s["iq_ref_max"], abs(d["iq_ref"]))
      s["iq_meas_max"] = max(s["iq_meas_max"], abs(d["iq_meas"]))
    else:
      s["vq_max"] = max(s["vq_max"], abs(d["vq"]))
      s["base_max"] = max(s["base_max"], abs(d["base_assist"]))
    # STATUS (d63b) is the same byte in both modes (mode 10 B6, mode 11 B0), so a rise is tracked across mode switches
    if d["p64"] and not self.p64_prev:
      self.p64_onsets += 1
      self.onsets_by_mode[mode] += 1
      s["onsets"] += 1
      if self.p64_onsets <= 20 or self.p64_onsets % 50 == 0:
        cur = (f"iq_ref {d['iq_ref']}, iq_meas {d['iq_meas']}, lkas_cmd {d['lkas_cmd']}" if mode == 10 else
               f"Vq {d['vq']}, rate_fb {d['rate_fb']}, base {d['base_assist']}")
        self.logs.append(f"EPS P64 onset #{self.p64_onsets} (mode {mode}): {cur}, engage {d['engage']}, bridge {d['bridge']}, "
                         f"wheel {wheel_deg:.1f} deg, v_ego {v_ego:.1f} m/s")
    self.p64_prev = d["p64"]

  def tick(self, dt: float = DT_CTRL) -> None:
    self.log_s += dt
    if self.log_s >= LOG_EVERY_S - 1e-6:
      self.log_s = 0.0
      a, b = self.stats[10], self.stats[11]
      if a["frames"] or b["frames"]:
        self.logs.append(f"EPS mode10/11: mode 10 {a['frames']} frames, P64 {a['p64']}, P66 {a['p66']}, onsets {a['onsets']}, "
                         f"max |iq_ref| {a['iq_ref_max']}, max |iq_meas| {a['iq_meas_max']}; mode 11 {b['frames']} frames, "
                         f"P64 {b['p64']}, P66 {b['p66']}, onsets {b['onsets']}, max |Vq| {b['vq_max']}, max |base| "
                         f"{b['base_max']}; drive onsets {self.p64_onsets} (mode 10 {self.onsets_by_mode[10]}, mode 11 "
                         f"{self.onsets_by_mode[11]})")
      self.stats = self._fresh()


# ---------------------------------------------------------------- modes 10 / 11 alternation (2026-12-15)
TELE_CONFIRM_S = 0.05     # the B7 tag must show the selected mode within this, else one resend, then "select failed"
TELE_CYCLE_FAIL_LOG = 20  # the first N failures get a line each, then every 100th (the 30 s summary counts them all)


class TeleCycle:
  """Mat's handoff "telemetry modes 10/11 alternation": every tele_period_s the next mode of tele_modes (default [10, 11],
  /data/t2f_tune.json) is selected with one 0xE4 byte-3 frame (0xBA = mode 10, 0xBB = mode 11); byte 3 is 0x00 on every
  other frame. The 0x6A5 B7 tag must show the mode within TELE_CONFIRM_S, else the select is resent once, then
  `EPS tele select failed` is logged and the next slot tries again. A tag that leaves the wanted mode inside a slot (an
  EPS reset or a silence) is re-selected the same way. A select goes out only while the tag is fresh (the EPS is talking)
  and on a frame that may carry it: a ready DRIVE frame (route 7c latched mode 10 from one engaged 0xBA frame) or a
  STANDBY frame (panda profile 9 allows 0xB0-0xBB there; the EPS reads byte 3 on every frame that passes its checks).
  Active only while the drive's telemetry mode (/data/HondaEpsTeleMode, meps/telemetry.TeleSelect) is 10 or 11; it then
  takes the place of TeleSelect's single select. [10] reproduces route 7c: one select, then nothing while the tag holds."""
  def __init__(self, modes=(10, 11), period_s: float = 0.25):
    self.modes = tuple(modes)
    self.period_s = float(period_s)
    self.idx = 0
    self.slot_s = 0.0
    self.want = self.modes[0]
    self.pending = True
    self.waiting = False
    self.wait_s = 0.0
    self.tries = 0
    self.failed_slot = False
    self.tag_mode = None
    self.stale_s = 1e9
    self.selects = self.confirms = self.resends = self.fails = 0
    self.confirmed_modes: set[int] = set()
    self.win = [0, 0, 0, 0]   # selects, confirms, resends, fails since the last summary
    self.log_s = 0.0
    self.logs: list[str] = []

  def configure(self, modes, period_s: float) -> None:
    if (tuple(modes), float(period_s)) != (self.modes, self.period_s):
      self.__init__(modes, period_s)

  @property
  def tag_fresh(self) -> bool:
    return self.tag_mode is not None and self.stale_s <= TAG_STALE_S + 1e-9

  def _arm(self) -> None:
    self.pending, self.waiting, self.tries, self.wait_s = True, False, 0, 0.0

  def step(self, eligible: bool, b7: int | None, b7_new: bool, tag_valid: bool = True) -> int | None:
    """Every frame. eligible: this frame may carry a select. Returns 0xBA / 0xBB to send this frame, or None."""
    if b7_new and b7 is not None and tag_valid:
      self.stale_s = 0.0
      self.tag_mode = tele_tag_mode(b7)
    else:
      self.stale_s += DT_CTRL
    self.slot_s += DT_CTRL
    if self.slot_s >= self.period_s - 1e-9:
      self.slot_s = 0.0
      self.idx = (self.idx + 1) % len(self.modes)
      self.want = self.modes[self.idx]
      self.failed_slot = False
      self._arm()          # a select still waiting for its confirm is superseded by the next mode (not a failure)
    fresh = self.tag_fresh
    if self.waiting:
      self.wait_s += DT_CTRL
      if fresh and self.tag_mode == self.want:
        self.waiting = self.pending = False
        self.confirms += 1
        self.win[1] += 1
        if self.want not in self.confirmed_modes:
          self.confirmed_modes.add(self.want)
          self.logs.append(f"EPS tele cycle: mode {self.want} confirmed by the B7 tag {self.wait_s * 1000:.0f} ms after "
                           f"select {self.selects} (try {self.tries})")
      elif self.wait_s >= TELE_CONFIRM_S - 1e-9:
        self.waiting = False
        if self.tries >= 2:
          self._fail("no confirm")
    elif not self.pending and not self.failed_slot and fresh and self.tag_mode != self.want:
      self._arm()      # the tag left the wanted mode inside the slot (EPS reset / silence): select it again
    if not (self.pending and not self.waiting and fresh and eligible):
      return None
    if self.tag_mode == self.want and self.tries == 0:
      self.pending = False    # already there (a one-mode cycle): no frame needed
      return None
    self.tries += 1
    self.selects += 1
    self.win[0] += 1
    if self.tries > 1:
      self.resends += 1
      self.win[2] += 1
    self.waiting, self.wait_s = True, 0.0
    return TELE_GUARD | self.want

  def _fail(self, why: str) -> None:
    self.pending = self.waiting = False
    self.failed_slot = True
    self.fails += 1
    self.win[3] += 1
    if self.fails <= TELE_CYCLE_FAIL_LOG or self.fails % 100 == 0:
      tag = self.tag_mode if self.tag_fresh else "none"
      self.logs.append(f"EPS tele select failed #{self.fails}: mode {self.want} ({TELE_MODE_NAMES[self.want]}) not in the B7 "
                       f"tag after {self.tries} selects ({why}), tag mode {tag}")

  def tick(self, dt: float = DT_CTRL) -> None:
    self.log_s += dt
    if self.log_s >= LOG_EVERY_S - 1e-6:
      self.log_s = 0.0
      s, c, r, f = self.win
      if s or f:
        self.logs.append(f"EPS tele cycle {list(self.modes)} every {self.period_s:g} s: selects {s}, confirmed {c}, resent {r}, "
                         f"failed {f}")
      self.win = [0, 0, 0, 0]


# ---------------------------------------------------------------- angle cap guard log
ACG_BATCH = 10   # frames per carlog line: every frame's values, one line per 0.1 s


class AcgLog:
  """angle_cap_guard.AngleCapGuard status into the rlog (cloudlog). While steering, every frame's requested effort (the
  sender's trajectory - wheel, before any effort limit), sent effort (the 0xE4 angle actually sent - wheel) and stage go
  out, ACG_BATCH frames per line:
    EPS acg g<gen> T|L cap <cap> v <v_ego>: req/sent/stage ...
  T = /data/t2f_tune.json in force (the module's cap / guard / backoff limit the effort); L = no file, today's chain (dwell
  limit + stall guard) limits it and the module only reports. Stage: n none, c cap, g stall-unwind guard, b arm backoff
  (the module's stage; under L what it would have done), then k if the stuck back-off limited the frame too. A config line
  at start and on every change (gen, loaded, cfg_err)."""
  def __init__(self):
    self.rows: list[str] = []
    self.head = None
    self.cfg_key = None
    self.logs: list[str] = []

  def config(self, tune) -> None:
    key = (tune.generation, tune.loaded, tune.error)
    if key == self.cfg_key:
      return
    self.cfg_key = key
    c = tune.cfg
    present = getattr(tune, "present", tune.loaded)
    state = ("in force" if tune.loaded else
             "has no cap_* / guard_* / arm_backoff_* key: legacy chain (dwell limit + stall guard)" if present else
             "absent or never parsed: legacy chain (dwell limit + stall guard)")
    f = getattr(tune, "fork", None)
    if f is not None:
      self.logs.append(f"EPS rearm/tele cfg: gen {tune.generation}, rearm {'on' if f['rearm_enable'] else 'off'} (trigger tq "
                       f"{f['rearm_trigger_tq']:g}, below {f['rearm_tq']:g} for {f['rearm_hold_s']:g} s), tele modes "
                       f"{list(f['tele_modes'])} every {f['tele_period_s']:g} s")
      if "chop_enable" in f:
        self.logs.append(f"EPS chop cfg: gen {tune.generation}, chop {'on' if f['chop_enable'] else 'off'}, fresh window "
                         f"{int(f['chop_fresh_window'])}, ramp-in {int(f['chop_ramp_enable'])} ({f['chop_ramp_start_frac']:g} "
                         f"-> 1 over {f['chop_ramp_s']:g} s), escalate {int(f['chop_escalate_enable'])} (within "
                         f"{f['chop_escalate_window_s']:g} s: x{f['chop_escalate_factor']:g} up to {f['chop_escalate_max_s']:g} s, "
                         f"reset after {f['chop_escalate_reset_s']:g} s), max speed {f['chop_max_speed']:g} m/s, settle "
                         f"{int(f['settle_enable'])} (|rate| < {f['settle_rate']:g} deg/s and |tq| < {f['settle_tq']:g} for {f['settle_s']:g} s)")
    self.logs.append(f"EPS acg cfg: gen {tune.generation}, {tune.path} {state}, cap {c['cap_deg_low']:g}/{c['cap_deg_high']:g} "
                     f"deg at {c['cap_v_low']:g}/{c['cap_v_high']:g} m/s, guard {int(c['guard_enable'])}, backoff "
                     f"{int(c['arm_backoff_enable'])}, cfg_err {tune.error}")

  def step(self, steering: bool, status: dict, tuned: bool, req_effort: float, sent_effort: float, stuck: bool,
           v_ego: float) -> None:
    if not steering:
      self.flush()
      return
    if not self.rows:
      self.head = (status.get("gen", 0), "T" if tuned else "L", status.get("cap", 0.0), v_ego)
    st = str(status.get("stage", "none"))[:1] + ("k" if stuck else "")
    self.rows.append(f"{req_effort:.1f}/{sent_effort:.1f}/{st}")
    if len(self.rows) >= ACG_BATCH:
      self.flush()

  def flush(self) -> None:
    if self.rows:
      g, t, cap, v = self.head
      self.logs.append(f"EPS acg g{g} {t} cap {cap:.1f} v {v:.1f}: " + " ".join(self.rows))
      self.rows = []
