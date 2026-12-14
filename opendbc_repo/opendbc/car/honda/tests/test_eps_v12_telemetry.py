"""EPS firmware V12/V13 telemetry + the SSV3 build-6 angle latch on the T2F Accord (meps/telemetry.py, meps/ssv3_latch.py).

  - byte 3 mode select (V13-BOOST fork interface spec 2026-12-13): 0xB0 | mode whenever the 0x6A5 tag's mode differs from
    the wanted mode, at most once per ~100 ms; re-select on the very first mode-0 frame after an EPS reset
  - selects wait for the SSV3 latch: 0x00 DRIVE frames until SS_STATUS byte 1 bit 5 is set, at least 2 s
  - the multiplier file never puts 0xA0 | code on the bus
  - the per-drive mode (fixed file / cycle counter / default 0) and the cycle order
  - 0x6A5 decode per mode (B7 tag first, mode-3 u16, mode-7 live code)
The car-level tests run the whole Accord angle-mode path with SS_STATUS and 0x6A5 scripted on the bus, and check every 0xE4
against panda's own safety code (libsafety, profile 9)."""
import logging
import os
import tempfile

import pytest

from opendbc.car.carlog import carlog
from opendbc.car.honda.meps import ssv3_latch as L
from opendbc.car.honda.meps import telemetry as T
from opendbc.car.honda.modified_eps import ModifiedEpsSettings
from opendbc.car.honda.tests.test_accord9g_angle_mode import accord
from opendbc.car.honda.tests.test_clarity_mode_switch import honda_checksum_ok
from opendbc.car.honda.tests.test_eps_torque_mult import MultCar, drive
from types import SimpleNamespace


# --- per-drive mode choice ---

def test_files_and_cycle_order():
  assert T.TELE_MODE_FLAG == "/data/HondaEpsTeleMode" and T.TELE_CYCLE_FLAG == "/data/HondaEpsTeleCycle"
  assert T.TELE_NEXT_FILE == "/data/HondaEpsTeleMode.next"
  assert T.CYCLE_ORDER[0] == 1 and sorted(T.CYCLE_ORDER) == list(range(8))   # home mode 1 first, every mode once


def test_pick_drive_mode():
  assert T.pick_drive_mode(None, False, None) == (0, T.SRC_DEFAULT, None)
  assert T.pick_drive_mode("5\n", True, "3") == (5, T.SRC_FIXED, None)            # a fixed mode wins, counter untouched
  assert T.pick_drive_mode("12", False, None) == (0, T.SRC_DEFAULT, None)         # invalid fixed file = no file (0-11 valid)
  assert T.pick_drive_mode("10", False, None) == (10, T.SRC_FIXED, None)          # V15-CHOPSRC mode 10
  assert T.pick_drive_mode(None, True, None) == (1, T.SRC_CYCLE, 1)
  assert T.pick_drive_mode(None, True, "x") == (1, T.SRC_CYCLE, 1)
  assert T.pick_drive_mode(None, True, "-3") == (1, T.SRC_CYCLE, 1)
  seen, nxt = [], None
  for _ in range(16):
    mode, src, nxt = T.pick_drive_mode(None, True, None if nxt is None else str(nxt))
    seen.append(mode)
  assert seen == list(T.CYCLE_ORDER) * 2


def test_drive_tele_mode_files_advance_once_per_start():
  from openpilot.starpilot.car.honda.modified_eps import drive_tele_mode
  with tempfile.TemporaryDirectory() as d:
    mf, cf, nf = (os.path.join(d, n) for n in ("HondaEpsTeleMode", "HondaEpsTeleCycle", "HondaEpsTeleMode.next"))
    assert drive_tele_mode(mf, cf, nf) == (0, "default", None) and not os.path.exists(nf)
    open(cf, "w").close()
    got = [drive_tele_mode(mf, cf, nf) for _ in range(9)]
    assert [g[0] for g in got] == list(T.CYCLE_ORDER) + [T.CYCLE_ORDER[0]]
    assert [g[2] for g in got[:8]] == list(T.CYCLE_ORDER[1:]) + [T.CYCLE_ORDER[0]]
    with open(mf, "w") as f:
      f.write("7\n")
    before = open(nf).read()
    assert drive_tele_mode(mf, cf, nf) == (7, "fixed", None) and open(nf).read() == before


def test_preferences_hold_the_drive_mode_across_refreshes():
  from openpilot.starpilot.car.honda.modified_eps import ModifiedEpsPreferences

  class P:
    def get(self, key, return_default=False):
      return None
  now = [0]
  prefs = ModifiedEpsPreferences(P(), clock=lambda: now[0], tele=(6, "cycle", 7))
  for _ in range(3):
    now[0] += 2_000_000_000
    v = prefs.current()
    assert (v.tele_mode, v.tele_source, v.tele_next) == (6, "cycle", 7)


# --- 0x6A5 V12 decode ---

def test_tag_first():
  d = T.decode_6a5_v12(bytes([0, 0, 0, 0, 0, 0, 0, 0x7F]))
  assert d["mode"] == 7 and d["arm"] and d["engage"] and d["mixen"] and d["mfresh"]
  d = T.decode_6a5_v12(bytes(7) + bytes([0x11]))
  assert d["mode"] == 1 and d["engage"] and not d["arm"] and not d["mixen"] and not d["mfresh"]


def test_decode_each_mode():
  b = bytes([0xAA, 0x00, 0x80, 0x01, 0xFF, 0xFE, 0x81])
  d0 = T.decode_6a5_v12(b + bytes([0x00]))
  assert d0["cap"] == 0xAA00 and d0["iq_ref"] == -32767 and d0["iq_meas_hi"] == -1 and d0["mix_out_hi"] == -2
  assert d0["demand_hi"] == -127
  d1 = T.decode_6a5_v12(b + bytes([0x01]))
  assert d1["iq_ref"] == -22016 and d1["iq_meas"] == -32767 and d1["mix_out"] == -2 and d1["de40_hi"] == -127
  d3 = T.decode_6a5_v12(b + bytes([0x03]))
  assert d3["dyn_cap"] == 0xAA00 and d3["thermal"] == 0x8001 and d3["field_weak"] == 0xFFFE   # u16, not s16
  d7 = T.decode_6a5_v12(bytes([0x03, 0x15, 0xFF, 0x00, 0x01, 0x15, 0x15, 0x57]))
  assert d7["mode"] == 7 and d7["code"] == 3 and d7["fresh_count"] == 0x15 and d7["vq"] == -256
  assert "placeholder_src_flag" in d7 and "placeholder_debounce" in d7
  for m in range(8):
    assert set(T.decode_6a5_v12(b + bytes([m]))) >= {name for name, _, _ in T.LAYOUT[m]}
  with pytest.raises(ValueError):
    T.decode_6a5_v12(bytes(5))


# --- TeleSelect: the V13-BOOST spec's re-select rule ---

GAP = round(T.RESELECT_GAP_S / 0.01)   # frames between two selects at most


def run_select(sel, n, drive=True, ready=True, tag=None, valid=True):
  return [sel.step(drive, ready, tag, tag is not None, valid) for _ in range(n)]


def test_select_only_on_ready_drive_frames_then_until_the_tag_agrees():
  sel = T.TeleSelect(1, T.SRC_CYCLE)
  assert run_select(sel, 50, drive=False, tag=0x10) == [None] * 50
  assert run_select(sel, 50, ready=False, tag=0x10) == [None] * 50
  out = run_select(sel, 3 * GAP, tag=0x10)                       # tag mode 0: select, again every ~100 ms
  assert [i for i, x in enumerate(out) if x is not None] == [0, GAP, 2 * GAP] and set(out) == {None, 0xB1}
  assert run_select(sel, 500, tag=0x11) == [None] * 500 and sel.confirmed


def test_select_rate_never_above_one_per_100ms():
  """A V12 EPS never shows mode 9: one select frame per RESELECT_GAP_S, never two in a row, never more."""
  sel = T.TeleSelect(9, T.SRC_FIXED)
  out = run_select(sel, 6000, tag=0x13)
  idx = [i for i, x in enumerate(out) if x is not None]
  assert all(out[i] == 0xB9 for i in idx) and len(idx) == 6000 // GAP
  assert all(b - a == GAP for a, b in zip(idx, idx[1:], strict=False))


def test_default_mode_0_selects_only_when_the_tag_differs():
  sel = T.TeleSelect()
  assert run_select(sel, 500) == [None] * 500                    # no tag: mode 0 is the EPS's power-on mode
  assert run_select(sel, 500, tag=0x10) == [None] * 500
  out = run_select(sel, GAP, tag=0x15)
  assert out[0] == 0xB0 and out[1:] == [None] * (GAP - 1)


def test_reselect_on_the_very_first_mode_0_frame_after_an_eps_reset():
  sel = T.TeleSelect(8, T.SRC_FIXED)
  run_select(sel, 5, tag=0x10)
  run_select(sel, 200, tag=0x90)                                 # mode 8 confirmed
  assert sel.confirmed
  assert sel.step(True, True, 0x10, True) == 0xB8                # the first frame showing mode 0: same frame
  assert not sel.confirmed and any("EPS reset?" in x for x in sel.logs)


def test_no_tag_one_initial_select_and_stale_or_invalid_tags_never_reselect():
  sel = T.TeleSelect(3, T.SRC_FIXED)
  out = run_select(sel, 300)
  assert out[0] == 0xB3 and out[1:] == [None] * 299
  sel = T.TeleSelect(3, T.SRC_FIXED)
  run_select(sel, 20, tag=0x03)
  assert [sel.step(True, True, 0x00, False) for _ in range(500)] == [None] * 500   # no new 0x6A5: unknown, not "reverted"
  sel = T.TeleSelect(3, T.SRC_FIXED)
  run_select(sel, 1)
  assert run_select(sel, 500, tag=0x05, valid=False) == [None] * 500   # a rolling counter, not a tag


# --- SSV3 latch ---

def latch_run(lt, n, drive_zero=True, new=False, latched=False):
  for _ in range(n):
    lt.observe(new, latched)
    lt.update(drive_zero)
  return lt.ready


def test_latch_no_board_ready_after_hold():
  lt = L.Ssv3AngleLatch()
  assert not latch_run(lt, 199)
  assert latch_run(lt, 1)


def test_latch_board_unlatched_holds_1x():
  lt = L.Ssv3AngleLatch()
  assert not latch_run(lt, 500, new=True, latched=False)
  assert latch_run(lt, 1, new=True, latched=True)                  # hold already passed: ready at the latch


def test_latch_lost_needs_the_hold_again_and_stale_board_is_not_ready():
  lt = L.Ssv3AngleLatch()
  assert latch_run(lt, 250, new=True, latched=True)
  assert not latch_run(lt, 1, new=True, latched=False)             # board watchdog reset
  assert not latch_run(lt, 150, new=True, latched=True)            # latched again, but < 2 s of 0x00 since
  assert latch_run(lt, 60, new=True, latched=True)
  assert not latch_run(lt, 60, new=False, latched=True)            # SS_STATUS stopped: stale


# --- the car path ---

class V12Car(MultCar):
  """MultCar plus the SSV3 board's SS_STATUS (10 Hz) and the V12 EPS's 0x6A5 (B7 = the tag) on the bus."""
  def __init__(self, ci, board=True, latch_on_drive=True, eps_mode=0, tele_mode=0, tele_source="default", **kw):
    self.board, self.latch_on_drive, self.board_latched = board, latch_on_drive, False
    self.eps_mode, self.eps_follows = eps_mode, True
    self.ss_counter = 0
    self.tele_mode, self.tele_source = tele_mode, tele_source
    super().__init__(ci, tele=True, ssv3_ready=False, **kw)

  def set(self, code, scale, dwell=True, min_speed=0.0):
    tm, ts = getattr(self, "tele_mode", 0), getattr(self, "tele_source", "default")
    self.ci.CC.modified_eps_settings = SimpleNamespace(current=lambda: ModifiedEpsSettings(
      dwell_limit=dwell, torque_mult_code=code, mult_lat_scale=scale, mult_min_speed=min_speed, tele_mode=tm,
      tele_source=ts))

  def frames(self):
    out = super().frames()
    if self.board and self.k % 10 == 0:
      self.ss_counter = (self.ss_counter + 1) % 4
      msg = self.packer.make_can_msg("SS_STATUS", self.bus.pt, {"VERSION_NUM": 3, "COUNTER": self.ss_counter,
                                                                 "ANGLE_MODE_LATCHED": int(self.board_latched)})
      out.append((msg[0], msg[1], msg[2]))
    m = self.eps_mode
    out.append((0x6A5, bytes(7) + bytes([0x10 | (m & 7) | ((m >> 3) & 1) << 7]), self.bus.pt))
    return out

  def step(self, lat, desired):
    dat, ok = super().step(lat, desired)
    # what the board and the EPS do with this frame
    if self.board and self.latch_on_drive and drive(dat) and dat[3] == 0 and honda_checksum_ok(dat):
      self.board_latched = True
    # the EPS's 0xE4 hook reads byte 3 on every frame that passes DLC / counter / checksum, DRIVE or STANDBY
    if 0xB0 <= dat[3] <= 0xB9 and self.eps_follows:
      self.eps_mode = dat[3] & 0xF
    return dat, ok


def collect(car, n, lat=True, desired=3.0):
  out = []
  for _ in range(n):
    dat, ok = car.step(lat, desired)
    assert ok, dat.hex()
    out.append(dat)
  return out


def test_ss_status_is_parsed_on_the_angle_accord_only():
  assert accord().CS.ssv3_latch is not None
  assert accord(angle=False).CS.ssv3_latch is None


def test_select_rides_on_standby_before_the_latch_and_the_multiplier_file_never_sends_a_code():
  """V14-NOSTALL (2026-12-14): the select goes out on a STANDBY frame at drive start (panda profile 9 allows 0xB0-0xB9 there;
  the board ignores byte 3 and never latches on STANDBY), so every DRIVE frame carries 0x00 and the board latches on the
  first one. Before, the select waited for the latch on a DRIVE frame."""
  car = V12Car(accord(), code=3, v=8.0, tele_mode=1, tele_source="cycle")
  frames = collect(car, 30, lat=False) + collect(car, 400)
  sel = [i for i, f in enumerate(frames) if f[3]]
  assert [frames[i][3] for i in sel] == [0xB1] and not drive(frames[sel[0]]) and sel[0] < 30   # one select, on STANDBY
  assert all(f[3] == 0x00 for f in frames if drive(f))
  assert car.board_latched and car.eps_mode == 1 and all(honda_checksum_ok(f) for f in frames)


def test_board_that_never_latches_keeps_drive_byte3_zero():
  """A board that never latches: DRIVE frames never carry anything but 0x00 (no select, no code there); the select can
  only have gone out on a STANDBY frame."""
  car = V12Car(accord(), code=3, v=8.0, latch_on_drive=False, tele_mode=1, tele_source="cycle")
  frames = collect(car, 600)
  assert all(f[3] == 0 for f in frames if drive(f))
  assert all(f[3] in (0x00, 0xB1) for f in frames if not drive(f))


def test_no_files_is_mode_0_and_never_a_select():
  car = V12Car(accord(), code=None, v=8.0)
  frames = collect(car, 300) + collect(car, 50, lat=False) + collect(car, 1000)
  assert {f[3] for f in frames} == {0x00}


def test_eps_reset_reselects_mode_8_on_the_first_mode_0_frame():
  lines = []

  class Grab(logging.Handler):
    def emit(self, record):
      lines.append(record.getMessage())
  h = Grab()
  carlog.addHandler(h)
  try:
    car = V12Car(accord(), code=None, v=8.0, tele_mode=8, tele_source="fixed")
    collect(car, 400)
    assert car.eps_mode == 8
    car.eps_mode = 0                       # EPS reset: the mode drops to 0
    frames = collect(car, 300)
  finally:
    carlog.removeHandler(h)
  assert frames[0][3] == 0xB8 and [f[3] for f in frames if f[3]] == [0xB8] and car.eps_mode == 8
  tl = [x for x in lines if x.startswith("EPS tele")]
  assert tl[0].startswith("EPS tele mode config: mode 8 (RSTDISC), source fixed")
  assert sum(x.startswith("EPS tele mode confirmed: tag mode 8") for x in tl) == 2


def test_v12_eps_never_takes_mode_9_selects_stay_rate_limited():
  car = V12Car(accord(), code=None, v=8.0, tele_mode=9, tele_source="fixed")
  car.eps_follows = False
  frames = collect(car, 100 * 20)
  sel = [i for i, f in enumerate(frames) if f[3]]
  assert all(frames[i][3] == 0xB9 for i in sel) and len(sel) <= 20 * 10 + 1
  assert all(b - a >= 10 for a, b in zip(sel, sel[1:], strict=False))
