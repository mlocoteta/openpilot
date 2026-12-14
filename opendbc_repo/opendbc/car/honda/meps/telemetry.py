"""EPS firmware V12/V13 telemetry (T2F Accord, angle mode): the 0xE4 byte-3 mode select, the 0x6A5 decode, the per-drive
mode choice, and the re-select rule CarController runs. Specs: analysis-2017accord notes/HANDOFF-2026-12-10-v12-CLOSEOUT.md
(V12) and the V13-BOOST fork interface spec 2026-12-13 (authoritative where they differ).

0xE4 byte 3 (V13-BOOST fork interface spec 2026-12-13, analysis-2017accord specs/openpilot-V13-BOOST-fork-interface-
2026-12-13.md; the packer's Honda checksum covers byte 3, the counter keeps advancing): one value per frame, picked by
CarController's priority scheduler (meps/boost.py schedule_byte3):
  1. 0xB0 | mode  when the 0x6A5 tag's mode differs from the wanted mode, at most once per RESELECT_GAP_S (TeleSelect below).
                  Latched in the EPS until an EPS reset (which drops it to mode 0); a select frame does not interrupt a boost
  2. 0xC0 | lever the boost stream while it is wanted and its gates pass (meps/boost.py)
  3. 0xC0         for CLEAR_FRAMES frames after the boost ends (0x00 is NOT boost-off)
  4. 0x00         stock
The raw multiplier 0xA0 | code (meps/torque_mult.py) is never sent: it bypasses every boost interlock and panda blocks it.
V11 ignores 0xB0 | mode (its guard is (byte 3 & 0xF8) == 0xA0), so a V11 EPS just never shows the mode in its tag.

EPS firmware V13 (analysis-2017accord notes/HANDOFF-2026-12-12-v13-flash-gate.md, builds/build_v13_rstdisc_mode8_t2f.py and
build_v13_boost_t2f.py) widens the selector guard to (byte 3 & 0xF0) == 0xB0, mode = low nibble, clamped 0..9, and adds:
  mode 8 RSTDISC  the reset-cause tap (undervolt debounce, R3 flag, watchdog-kick latch, periodic tick, supply, brown-out)
  mode 9 BOOST    the boost view (BOOST_REQ, BOOST_EFF, BOOST_STATE, the multiplier code in force, the hold limiter 0x6b64,
                  the multiplier FRESH countdown); only the V13-BOOST image has it (meps/boost.py)
The B7 tag carries the mode's high bit in bit 7: mode = (b7 & 7) | (b7 >> 7) << 3 (modes 0-7 keep bit 7 = 0, the V12 tag).
A V12 EPS does not take 0xB8 / 0xB9 (its tag never confirms: TeleSelect keeps one select per 100 ms, harmless there).

0x6A5 (src 0, ~246 Hz, no checksum; meps/limit_diag.py keeps the 8 raw bytes, the DBC has no fields): read B7 first.
  mode = (b7 & 7) | ((b7 >> 7) & 1) << 3, arm = (b7 >> 3) & 1 (anti-stall cutter armed), engage = (b7 >> 4) & 1,
  mixen = (b7 >> 5) & 1, mfresh = (b7 >> 6) & 1. 16-bit fields are high byte first; a rare +-256 "tear" is possible (the EPS
writes hi and lo separately). An EPS reset zeroes the mode, so the tag snaps to mode 0: TeleSelect re-selects on the very
first 0x6A5 frame that shows it (mode 8's reset-cause bytes must be read right after the reset).

Per drive (openpilot side, starpilot/car/honda/modified_eps.py, once per card start = once per onroad start):
  /data/HondaEpsTeleMode   "0".."9": that mode on every drive (wins over the cycle); 8 / 9 need EPS V13
  /data/HondaEpsTeleCycle  present: CYCLE_ORDER[i], i read from /data/HondaEpsTeleMode.next (absent / invalid = 0), then
                           i + 1 written back, so the next onroad start uses the next mode
  neither                  mode 0 (HEADROOM, the EPS's power-on mode): a select only when the tag shows another mode
"""
from opendbc.car import DT_CTRL

TELE_MODE_FLAG = "/data/HondaEpsTeleMode"
TELE_CYCLE_FLAG = "/data/HondaEpsTeleCycle"
TELE_NEXT_FILE = "/data/HondaEpsTeleMode.next"

TELE_GUARD = 0xB0
TELE_GUARD_MASK = 0xF0    # V13's guard (mode = low nibble); V12 masked 0xF8, the same bytes for modes 0-7
MAX_MODE = 11
MODE_NAMES = {0: "HEADROOM", 1: "INNER", 2: "MIXIN", 3: "CLAMPS", 4: "PIDTERMS", 5: "PID-IO", 6: "PATHS", 7: "STATE",
              8: "RSTDISC", 9: "BOOST", 10: "CHOP-I", 11: "CHOP-S"}
# V15-CHOPSRC (desktop df87ac34, 2026-12-14): modes 10 / 11 (0xE4 byte 3 0xBA / 0xBB), pin-only like 8 / 9. A V14 EPS tags a
# 0xBA frame as mode 10 too (the tag is the raw TELE_MODE) but sends mode-0 content: meps/v15.build_is_v15 tells them apart.
# the closeout's schedule, one mode per drive: home mode 1 (inner loop: grinding ripple, anti-stall cut, reset slam) first,
# then its probes 0 (headroom / demand), 6 (serial vs 0xE4 source), 7 (Vq + live code), 3 / 5 (clamp rails / chatter), then
# the two it does not name (2 mix inputs, 4 PID terms)
# Modes 8 and 9 are pin-only (/data/HondaEpsTeleMode = 8 / 9), not in the cycle: both exist only on V13 (on V12 the tag never
# confirms), mode 8 is a targeted reset-cause drive and mode 9 only reads anything with
# the boost enabled (meps/boost.py), so cycling them would spend two of every ten drives on empty views.
CYCLE_ORDER = (1, 0, 6, 7, 3, 5, 2, 4)

SRC_DEFAULT, SRC_FIXED, SRC_CYCLE = "default", "fixed", "cycle"

RESELECT_GAP_S = 0.1      # at most one mode-select frame per ~100 ms (spec)
TAG_STALE_S = 0.1         # no new 0x6A5 for this long: the tag is unknown, no re-select
SELECT_LOG_GAP_S = 5.0    # select log lines while the tag keeps disagreeing (a V12 EPS never shows mode 8 / 9)


def parse_mode(text: str | None) -> int | None:
  """A mode file's content: "0".."11" -> that mode, anything else (absent, text, out of range) -> None."""
  if text is None:
    return None
  t = text.strip()
  return int(t) if t.isascii() and t.isdigit() and len(t) <= 2 and int(t) <= MAX_MODE and str(int(t)) == t else None


def parse_index(text: str | None) -> int:
  """The cycle counter file: a non-negative integer -> mod len(CYCLE_ORDER), anything else -> 0 (mode 1 first)."""
  try:
    v = int((text or "").strip())
  except ValueError:
    return 0
  return v % len(CYCLE_ORDER) if v >= 0 else 0


def pick_drive_mode(mode_text: str | None, cycle_present: bool, next_text: str | None) -> tuple[int, str, int | None]:
  """(mode, source, the counter value to write back or None). Pure: the caller does the file I/O."""
  fixed = parse_mode(mode_text)
  if fixed is not None:
    return fixed, SRC_FIXED, None
  if cycle_present:
    i = parse_index(next_text)
    return CYCLE_ORDER[i], SRC_CYCLE, (i + 1) % len(CYCLE_ORDER)
  return 0, SRC_DEFAULT, None


def valid_mode(mode) -> int:
  """0..MAX_MODE, anything else 0 (the firmware's own clamp: V13/V14 mode > 9 -> 0, V15 mode > 11 -> 0)."""
  m = int(mode)
  return m if 0 <= m <= MAX_MODE else 0


def tele_byte3(mode: int) -> int:
  return TELE_GUARD | valid_mode(mode)


def tag_mode(b7: int) -> int:
  """The mode in a B7 tag: bits 2:0 plus the V13 high bit 7 (bit 7 is 0 on V12, so modes 0-7 decode as before)."""
  b7 = int(b7)
  return (b7 & 0x7) | ((b7 >> 7) & 1) << 3


def tag(b7: int) -> dict:
  b7 = int(b7)
  return dict(mode=tag_mode(b7), arm=bool(b7 & 0x08), engage=bool(b7 & 0x10), mixen=bool(b7 & 0x20), mfresh=bool(b7 & 0x40))


def _s16(d, i):
  return int.from_bytes(bytes(d[i:i + 2]), "big", signed=True)


def _u16(d, i):
  return int.from_bytes(bytes(d[i:i + 2]), "big")


def _s8(d, i):
  return d[i] - 256 if d[i] >= 128 else d[i]


# per mode: (name, kind, byte offset) for B0..B6; kinds s16 / u16 / s8 / u8. Mode-7 B5/B6 are FRESH placeholders (src_flag
# and the anti-stall debounce counter were not located): decoded under their placeholder names, not to be relied on.
LAYOUT = {
  0: (("cap", "u16", 0), ("iq_ref", "s16", 2), ("iq_meas_hi", "s8", 4), ("mix_out_hi", "s8", 5), ("demand_hi", "s8", 6)),
  1: (("iq_ref", "s16", 0), ("iq_meas", "s16", 2), ("mix_out", "s16", 4), ("de40_hi", "s8", 6)),
  2: (("base", "s16", 0), ("lkas_cmd", "s16", 2), ("lkas_gain", "u16", 4), ("mix_out_hi", "s8", 6)),
  3: (("dyn_cap", "u16", 0), ("thermal", "u16", 2), ("field_weak", "u16", 4), ("de40_hi", "s8", 6)),
  4: (("p", "s16", 0), ("d", "s16", 2), ("i", "s16", 4), ("sum_hi", "s8", 6)),
  5: (("error", "s16", 0), ("feedback", "s16", 2), ("post_clamp_cmd", "s16", 4), ("taper_hi", "s8", 6)),
  6: (("driver", "s16", 0), ("serial", "s16", 2), ("clamped", "s16", 4), ("engaged", "s8", 6)),
  7: (("staged_code", "u8", 0), ("fresh_count", "u8", 1), ("vq", "s16", 2), ("engage_cell", "u8", 4),
      ("placeholder_src_flag", "u8", 5), ("placeholder_debounce", "u8", 6)),
  # V13 mode 8 RSTDISC, log only (spec): B0 undervoltage debounce 0-3, B1 R3 trip flag, B2 watchdog-kick-disable, B3 tick
  # low byte (frozen = the ISR hung), B4:B5 supply ADC, B6 brown-out counter (non-zero right after a reset = soft R3/DTC
  # reset, zero = hard reset)
  8: (("uv_debounce", "u8", 0), ("r3_trip", "u8", 1), ("wdt_kick_disable", "u8", 2), ("tick_lo", "u8", 3),
      ("supply_adc", "u16", 4), ("brownout", "u8", 6)),
  # V13-BOOST mode 9 BOOST (spec): B0 REQ (what the EPS heard), B1 EFF (what is active), B2 REQ | EFF << 2, B3 MULT (3 = x2
  # applied), B4:B5 the 0x6b64 derate counter (s16), B6 multiplier freshness
  9: (("req", "u8", 0), ("eff", "u8", 1), ("state", "u8", 2), ("mult", "u8", 3), ("derate", "s16", 4), ("mfresh_count", "u8", 6)),
  # V15-CHOPSRC mode 10 CHOP-I: iq_ref, iq_meas, LKAS cmd (6d94), STATUS d63b (bit 6 P64 low = FAULT, bit 7 P66, bit 5 bridge)
  10: (("iq_ref", "s16", 0), ("iq_meas", "s16", 2), ("lkas_cmd", "s16", 4), ("status", "u8", 6)),
  # V15-CHOPSRC mode 11 CHOP-S: STATUS, Vq, the rate PID's low-passed rate feedback (eb8c), base assist (d814)
  11: (("status", "u8", 0), ("vq", "s16", 1), ("rate_fb", "s16", 3), ("base_assist", "s16", 5)),
}
_READ = {"s16": _s16, "u16": _u16, "s8": _s8, "u8": lambda d, i: d[i]}


def decode_6a5_v12(dat) -> dict:
  """One V12 0x6A5 frame: the B7 tag (mode, arm, engage, mixen, fresh) plus the mode's fields."""
  if len(dat) != 8:
    raise ValueError(f"0x6A5 is 8 bytes, got {len(dat)}")
  out = tag(dat[7])
  for name, kind, off in LAYOUT.get(out["mode"], ()):   # 12-15: no layout (the firmware clamps them to 0)
    out[name] = _READ[kind](dat, off)
  if out["mode"] == 7:
    out["code"] = out["staged_code"] & 0x7
  elif out["mode"] == 9:
    out["derate_torque"] = derate_torque(out["derate"])
  elif out["mode"] in (10, 11):
    st = out["status"]
    out.update(p64=(st >> 6) & 1, p66=(st >> 7) & 1, bridge=(st >> 5) & 1)
  return out


DERATE_FULL = 0x7FFF        # counter at full authority -> 3839
DERATE_FLOOR = 0x12AC       # counter at the floor -> 1996


def derate_ceiling(c: int) -> int:
  """The 0x6b64 derate counter -> the held-turn ceiling: min(0x5447, 0x24eb + ((c * 0x5eba) >> 16))."""
  return min(0x5447, 0x24EB + ((int(c) * 0x5EBA) >> 16))


def derate_torque(c: int) -> int:
  """The derate counter -> the torque the ceiling allows: ceiling * 0x2d90 >> 16 (3839 at 0x7fff, 1996 at 0x12ac)."""
  return (derate_ceiling(c) * 0x2D90) >> 16


class TeleSelect:
  """The telemetry mode select, per frame, highest priority in the byte-3 scheduler (meps/boost.py schedule_byte3).

  step(drive, ready, b7, b7_new, tag_valid, standby, reset_count) -> 0xB0 | mode to send this frame, or None.
    drive        this frame goes out as DRIVE (panda allows a select there with lateral allowed)
    ready        the SSV3 angle latch is confirmed (meps/ssv3_latch.py), so the board no longer needs DRIVE byte 3 = 0x00
    b7           the latest 0x6A5 B7 (None: no 0x6A5 seen); b7_new: a new 0x6A5 arrived since the last frame
    tag_valid    B7 is a V12/V13 tag, not the DIAG build's rolling counter (meps/limit_diag.EpsLimitDiag.tag_layout)
    standby      this frame goes out as STANDBY (0x0D, zero target). V14-NOSTALL handoff 2026-12-14: panda (profile 9)
                 lets a STANDBY frame carry 0xB0-0xB9 whether lateral is allowed or not, and the EPS's 0xE4 hook reads
                 byte 3 on every frame that passes its checks. The SSV3 board ignores byte 3 and never latches on STANDBY,
                 so no `ready` is needed there. Before this, selects went out only on ready DRIVE frames: route 72
                 selected mode 8 33.7 s into the drive (2 s after lateral first engaged), route 75 not in its first
                 minute, and route 73's three resets stayed in mode 0 for 8.7 / 27 / 2.2 s, until lateral came back
    reset_count  meps/reset_watch's EPS reset count (0x6A2 gap > 60 ms, counter resumed at 1); None: not tracked
  Rule (spec): when the fresh tag's mode differs from the wanted mode, send 0xB0 | mode, at most once per RESELECT_GAP_S.
  With no tag yet, one initial select goes out (mode != 0 only: mode 0 is the EPS's own power-on mode). An EPS reset
  (reset_count moved, or the tag dropped to another mode) re-selects on the very next frame that may carry it, without
  waiting for the 100 ms gap or a fresh tag, and repeats every RESELECT_GAP_S until the tag confirms. Log lines are queued
  on `logs`."""
  def __init__(self, mode: int = 0, source: str = SRC_DEFAULT):
    self.mode = valid_mode(mode)
    self.source = source
    self.selects = 0
    self.initial_done = False
    self.confirmed = False
    self.since_select_s = 1e9
    self.stale_s = 1e9
    self.tag_mode = None
    self.select_log_s = 1e9
    self.reset_count = None
    self.reset_pending = False   # an EPS reset was seen and the tag has not confirmed the mode since
    self.selects_at_reset = 0    # a confirm after a reset needs a select sent after it
    self.resets = 0
    self.force_now = False       # force_reselect: skip the 100 ms gap once
    self.logs: list[str] = []

  def force_reselect(self, why: str) -> None:
    """An event that may have reset the EPS's mode without a 0x6A2 reset count (the EPS came back after a silence):
    re-select on the next frame that may carry it, as after a reset."""
    if self.mode == 0:
      return
    self.reset_pending = True
    self.force_now = True
    self.selects_at_reset = self.selects
    self.confirmed = False
    self.logs.append(f"EPS tele: {why}: re-selecting mode {self.mode} ({MODE_NAMES[self.mode]}) on the next frame")

  def configure(self, mode: int, source: str) -> None:
    """The per-drive choice can only change on a new drive (card restart); a change here restarts the state."""
    if (valid_mode(mode), source) != (self.mode, self.source):
      self.__init__(mode, source)

  @property
  def tag_fresh(self) -> bool:
    return self.tag_mode is not None and self.stale_s <= TAG_STALE_S + 1e-9

  def step(self, drive: bool, ready: bool, b7: int | None, b7_new: bool, tag_valid: bool = True, standby: bool = False,
           reset_count: int | None = None) -> int | None:
    self.since_select_s += DT_CTRL
    self.select_log_s += DT_CTRL
    fresh_reset = self.force_now
    self.force_now = False
    if reset_count is not None:
      if self.reset_count is not None and reset_count != self.reset_count and self.mode != 0:
        fresh_reset = True
        self.resets += 1
        self.reset_pending = True
        self.selects_at_reset = self.selects
        self.confirmed = False
        self.logs.append(f"EPS tele: EPS reset #{reset_count} (0x6A2): re-selecting mode {self.mode} ({MODE_NAMES[self.mode]})"
                         f" on the next frame")
      self.reset_count = reset_count
    if b7_new and b7 is not None and tag_valid:
      self.stale_s = 0.0
      m = tag_mode(b7)
      if m != self.tag_mode:
        if self.confirmed and m != self.mode:
          self.logs.append(f"EPS tele tag: mode {m} (selected {self.mode}, {MODE_NAMES[self.mode]}): EPS reset? re-selecting")
          self.confirmed = False
          self.reset_pending = True
          self.selects_at_reset = self.selects
          fresh_reset = True
      self.tag_mode = m
      if m == self.mode and not self.confirmed and self.selects > self.selects_at_reset:
        self.confirmed = True
        self.reset_pending = False
        self.logs.append(f"EPS tele mode confirmed: tag mode {m} ({MODE_NAMES[m]}) {self.since_select_s:.2f} s after select "
                         f"{self.selects}")
    else:
      self.stale_s += DT_CTRL

    if not ((drive and ready) or (standby and not drive)):
      return None
    if self.reset_pending:
      # right after an EPS reset: the tag may still show the old mode or be stale while the EPS reboots; select anyway
      want = True
      gap_ok = fresh_reset or self.since_select_s >= RESELECT_GAP_S - 1e-6
    elif self.tag_fresh:
      self.initial_done = True       # a tag was seen: no blind initial select is needed any more
      want = self.tag_mode != self.mode
      gap_ok = self.since_select_s >= RESELECT_GAP_S - 1e-6
    else:
      want = not self.initial_done and self.mode != 0
      gap_ok = self.since_select_s >= RESELECT_GAP_S - 1e-6
    if not want or not gap_ok:
      return None
    self.initial_done = True
    self.selects += 1
    self.since_select_s = 0.0
    if self.select_log_s >= SELECT_LOG_GAP_S - 1e-6 or self.selects == 1 or fresh_reset:
      self.select_log_s = 0.0
      tag_txt = str(self.tag_mode) if self.tag_fresh else "none"
      self.logs.append(f"EPS tele select: mode {self.mode} ({MODE_NAMES[self.mode]}), tag mode {tag_txt}, selects {self.selects}"
                       f", on {'DRIVE' if drive else 'STANDBY'}")
    return tele_byte3(self.mode)
