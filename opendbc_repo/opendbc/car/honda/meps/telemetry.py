"""EPS firmware V12 debug telemetry (T2F Accord, angle mode): the 0xE4 byte-3 selector, the 0x6A5 mode decode, the per-drive
mode choice, and the burst / re-burst state machine CarController runs. Spec: analysis-2017accord
notes/HANDOFF-2026-12-10-v12-CLOSEOUT.md (dash rwd 6ab5aa84..., plus fc8453e0...).

0xE4 byte 3 on V12 (three disjoint guards; the packer's Honda checksum covers byte 3, the counter keeps advancing):
  0x00         release the multiplier to true 1x (STAGED_CODE = 0, FRESH = 0); does NOT reset the telemetry mode
  0xA0 | code  multiplier code (meps/torque_mult.py), sent continuously to hold a factor
  0xB0 | mode  telemetry mode select, BURST ONLY: BURST_FRAMES frames, then back to 0x00 / 0xA0 | code. A continuous 0xB0
               stream refreshes FRESH and would keep a stale multiplier alive, so a burst is never longer and never more
               often than REBURST_GAP_S.
V11 ignores 0xB0 | mode (its guard is (byte 3 & 0xF8) == 0xA0), so a V11 EPS just never shows the mode in its tag.

EPS firmware V13 (analysis-2017accord notes/HANDOFF-2026-12-12-v13-flash-gate.md, builds/build_v13_rstdisc_mode8_t2f.py and
build_v13_boost_t2f.py) widens the selector guard to (byte 3 & 0xF0) == 0xB0, mode = low nibble, clamped 0..9, and adds:
  mode 8 RSTDISC  the reset-cause tap (undervolt debounce, R3 flag, watchdog-kick latch, periodic tick, supply, brown-out)
  mode 9 BOOST    the boost view (BOOST_REQ, BOOST_EFF, BOOST_STATE, the multiplier code in force, the hold limiter 0x6b64,
                  the multiplier FRESH countdown); only the V13-BOOST image has it (meps/boost.py)
The B7 tag carries the mode's high bit in bit 7: mode = (b7 & 7) | (b7 >> 7) << 3 (modes 0-7 keep bit 7 = 0, the V12 tag).
A V12 EPS does not take 0xB8 / 0xB9 (its tag never confirms; TeleSelect gives up after MAX_REBURSTS).

0x6A5 on V12 (src 0, ~246 Hz): read B7 first. B7 = mode | arm << 3 | engage << 4 | mixen << 5 | (FRESH > 0) << 6, where bits
2:0 are TELE_MODE (on V11 they were the live multiplier code; on V12 the live code is mode 7 B0). 16-bit fields are hi byte
first; a rare +-256 "tear" is possible (the EPS writes hi and lo separately). An EPS reset zeroes TELE_MODE, so the tag snaps
to mode 0: CarController re-bursts the selected mode when the tag disagrees.

Per drive (openpilot side, starpilot/car/honda/modified_eps.py, once per card start = once per onroad start):
  /data/HondaEpsTeleMode   "0".."9": that mode on every drive (wins over the cycle); 8 / 9 need EPS V13
  /data/HondaEpsTeleCycle  present: CYCLE_ORDER[i], i read from /data/HondaEpsTeleMode.next (absent / invalid = 0), then
                           i + 1 written back, so the next onroad start uses the next mode
  neither                  mode 0 (HEADROOM, the V11 frame), one initial burst per drive and no re-bursts
"""
from opendbc.car import DT_CTRL

TELE_MODE_FLAG = "/data/HondaEpsTeleMode"
TELE_CYCLE_FLAG = "/data/HondaEpsTeleCycle"
TELE_NEXT_FILE = "/data/HondaEpsTeleMode.next"

TELE_GUARD = 0xB0
TELE_GUARD_MASK = 0xF0    # V13's guard (mode = low nibble); V12 masked 0xF8, the same bytes for modes 0-7
MAX_MODE = 9
MODE_NAMES = {0: "HEADROOM", 1: "INNER", 2: "MIXIN", 3: "CLAMPS", 4: "PIDTERMS", 5: "PID-IO", 6: "PATHS", 7: "STATE",
              8: "RSTDISC", 9: "BOOST"}
# the closeout's schedule, one mode per drive: home mode 1 (inner loop: grinding ripple, anti-stall cut, reset slam) first,
# then its probes 0 (headroom / demand), 6 (serial vs 0xE4 source), 7 (Vq + live code), 3 / 5 (clamp rails / chatter), then
# the two it does not name (2 mix inputs, 4 PID terms)
# Modes 8 and 9 are pin-only (/data/HondaEpsTeleMode = 8 / 9), not in the cycle: both exist only on V13 (on V12 the tag never
# confirms and the drive would burn its re-bursts), mode 8 is a targeted reset-cause drive and mode 9 only reads anything with
# the boost enabled (meps/boost.py), so cycling them would spend two of every ten drives on empty views.
CYCLE_ORDER = (1, 0, 6, 7, 3, 5, 2, 4)

SRC_DEFAULT, SRC_FIXED, SRC_CYCLE = "default", "fixed", "cycle"

BURST_FRAMES = 4          # 3-5 per the closeout
REBURST_GAP_S = 1.0       # at most one burst per second
TAG_MISMATCH_S = 0.25     # the tag must disagree this long (fresh frames, DRIVE) before a re-burst
TAG_STALE_S = 0.1         # no new 0x6A5 for this long: the tag is unknown, no re-burst
MAX_REBURSTS = 30         # per drive; then give up (a V11 EPS never shows the mode)
TAG_LOG_GAP_S = 1.0


def parse_mode(text: str | None) -> int | None:
  """A mode file's content: "0".."9" -> that mode, anything else (absent, text, out of range) -> None."""
  if text is None:
    return None
  t = text.strip()
  return int(t) if len(t) == 1 and t in "0123456789" else None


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
  """0..MAX_MODE, anything else 0 (the firmware's own clamp: mode > 9 -> 0)."""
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
  return dict(mode=tag_mode(b7), arm=bool(b7 & 0x08), engage=bool(b7 & 0x10), mixen=bool(b7 & 0x20), fresh=bool(b7 & 0x40))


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
  # V13 mode 8 RSTDISC (build_v13_rstdisc_mode8_t2f.py row 8: gp+0x50CD 58B5 4D63 4928 567B 567A 67C4)
  8: (("debounce", "u8", 0), ("r3_flag", "u8", 1), ("kick_disable", "u8", 2), ("tick_lo", "u8", 3), ("supply", "u16", 4),
      ("brownout", "u8", 6)),
  # V13-BOOST mode 9 BOOST (build_v13_boost_t2f.py row 9: gp+0x6BB4 6BB7 6BB8 6BAD 6B65 6B64 6BAE)
  9: (("boost_req", "u8", 0), ("boost_eff", "u8", 1), ("boost_state", "u8", 2), ("staged_code", "u8", 3),
      ("hold_limit", "u16", 4), ("mult_fresh", "u8", 6)),
}
_READ = {"s16": _s16, "u16": _u16, "s8": _s8, "u8": lambda d, i: d[i]}


def decode_6a5_v12(dat) -> dict:
  """One V12 0x6A5 frame: the B7 tag (mode, arm, engage, mixen, fresh) plus the mode's fields."""
  if len(dat) != 8:
    raise ValueError(f"0x6A5 is 8 bytes, got {len(dat)}")
  out = tag(dat[7])
  for name, kind, off in LAYOUT[out["mode"]]:
    out[name] = _READ[kind](dat, off)
  if out["mode"] == 7:
    out["code"] = out["staged_code"] & 0x7
  elif out["mode"] == 9:
    out["code"] = out["staged_code"] & 0x7
    out["req_a"], out["req_b"] = bool(out["boost_req"] & 1), bool(out["boost_req"] & 2)
    out["eff_a"], out["eff_b"] = bool(out["boost_eff"] & 1), bool(out["boost_eff"] & 2)
  return out


class TeleSelect:
  """Per frame, after the torque multiplier's commit: whether this frame's byte 3 is a telemetry select (0xB0 | mode).

  step(drive, ready, b7, b7_new) -> the byte 3 to send instead of the multiplier byte, or None.
    drive  this frame goes out as DRIVE (bursts only ride DRIVE frames: the EPS parses them, and the SSV3 board has latched)
    ready  the SSV3 angle latch is confirmed (meps/ssv3_latch.py), so the board no longer needs byte 3 = 0x00
    b7     the latest 0x6A5 B7 (None: no 0x6A5 seen), b7_new: a new 0x6A5 arrived since the last frame
  The initial burst goes out on the first ready DRIVE frame of the drive. Afterwards (fixed / cycle source only) a tag that
  disagrees with the mode for TAG_MISMATCH_S of fresh DRIVE frames triggers a re-burst, at most every REBURST_GAP_S and
  MAX_REBURSTS per drive. Log lines are queued on `logs` for CarController to send through carlog."""
  def __init__(self, mode: int = 0, source: str = SRC_DEFAULT):
    self.mode = valid_mode(mode)
    self.source = source
    self.burst_left = 0
    self.bursts = 0
    self.rebursts = 0
    self.initial_done = False
    self.confirmed = False
    self.gave_up = False
    self.since_burst_s = 1e9
    self.mismatch_s = 0.0
    self.stale_s = 1e9
    self.tag_mode = None
    self.tag_log_s = 1e9
    self.logs: list[str] = []

  def configure(self, mode: int, source: str) -> None:
    """The per-drive choice can only change on a new drive (card restart); a change here restarts the state."""
    if (valid_mode(mode), source) != (self.mode, self.source):
      self.__init__(mode, source)

  def _start_burst(self, reason: str) -> None:
    self.burst_left = BURST_FRAMES
    self.bursts += 1
    self.since_burst_s = 0.0
    self.mismatch_s = 0.0
    tag_txt = "none" if self.tag_mode is None else str(self.tag_mode)
    self.logs.append(f"EPS tele burst: mode {self.mode} ({MODE_NAMES[self.mode]}), {reason}, tag mode {tag_txt}, "
                     f"bursts {self.bursts}, rebursts {self.rebursts}")

  def step(self, drive: bool, ready: bool, b7: int | None, b7_new: bool) -> int | None:
    self.since_burst_s += DT_CTRL
    self.tag_log_s += DT_CTRL
    if b7_new and b7 is not None:
      self.stale_s = 0.0
      m = tag_mode(b7)
      if m != self.tag_mode and self.tag_log_s >= TAG_LOG_GAP_S:
        self.tag_log_s = 0.0
        self.logs.append(f"EPS tele tag: mode {m}, selected {self.mode} ({MODE_NAMES[self.mode]}), source {self.source}")
      self.tag_mode = m
      if m == self.mode and self.initial_done and not self.confirmed:
        self.confirmed = True
        self.logs.append(f"EPS tele mode confirmed: tag mode {m} ({MODE_NAMES[m]}) after {self.since_burst_s:.2f} s")
    else:
      self.stale_s += DT_CTRL

    if self.burst_left > 0:
      if drive:
        self.burst_left -= 1
        return tele_byte3(self.mode)
      self.burst_left = 0   # disengaged mid-burst: cut it short; the tag check decides whether to repeat it
      return None
    if not (drive and ready):
      self.mismatch_s = 0.0
      return None
    if not self.initial_done:
      self.initial_done = True
      self._start_burst("initial")
      self.burst_left -= 1
      return tele_byte3(self.mode)
    if self.source == SRC_DEFAULT or self.gave_up:
      return None
    fresh = self.tag_mode is not None and self.stale_s <= TAG_STALE_S
    if fresh and self.tag_mode != self.mode:
      self.mismatch_s += DT_CTRL
    else:
      self.mismatch_s = 0.0
    if self.mismatch_s >= TAG_MISMATCH_S - 1e-6 and self.since_burst_s >= REBURST_GAP_S - 1e-6:
      if self.rebursts >= MAX_REBURSTS:
        self.gave_up = True
        self.logs.append(f"EPS tele mode: giving up after {self.rebursts} rebursts, tag stays mode {self.tag_mode} "
                         f"(selected {self.mode}; V11 EPS?)")
        return None
      self.rebursts += 1
      self.confirmed = False
      self._start_burst("reburst")
      self.burst_left -= 1
      return tele_byte3(self.mode)
    return None
