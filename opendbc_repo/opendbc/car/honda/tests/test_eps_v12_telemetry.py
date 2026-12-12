"""EPS firmware V12 debug telemetry + the SSV3 build-6 angle latch on the T2F Accord (meps/telemetry.py, meps/ssv3_latch.py).

  - byte 3 selector: 0x00 release, 0xA0 | code multiplier, 0xB0 | mode telemetry select in bursts of BURST_FRAMES only
  - the multiplier waits for the SSV3 latch: 0x00 DRIVE frames until SS_STATUS byte 1 bit 5 is set, at least 2 s
  - the per-drive mode (fixed file / cycle counter / default 0) and the cycle order
  - re-burst when the 0x6A5 B7 tag shows the EPS lost the mode (a reset zeroes it), rate-limited and capped
  - 0x6A5 V12 decode per mode (B7 tag first, mode-3 u16, mode-7 live code)
The car-level tests run the whole Accord angle-mode path with SS_STATUS and 0x6A5 scripted on the bus, and check every 0xE4
against panda's own safety code (libsafety, profile 9)."""
import logging
import os
import tempfile

import pytest

from opendbc.car.carlog import carlog
from opendbc.car.honda.meps import ssv3_latch as L
from opendbc.car.honda.meps import telemetry as T
from opendbc.car.honda.meps import torque_mult as M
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
  assert T.pick_drive_mode("10", False, None) == (0, T.SRC_DEFAULT, None)         # invalid fixed file = no file (0-9 valid)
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
  assert d["mode"] == 7 and d["arm"] and d["engage"] and d["mixen"] and d["fresh"]
  d = T.decode_6a5_v12(bytes(7) + bytes([0x11]))
  assert d["mode"] == 1 and d["engage"] and not d["arm"] and not d["mixen"] and not d["fresh"]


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


# --- TeleSelect state machine ---

def run_select(sel, n, drive=True, ready=True, tag=None):
  out = []
  for _ in range(n):
    out.append(sel.step(drive, ready, tag, tag is not None))
  return out


def test_initial_burst_only_on_ready_drive_frames():
  sel = T.TeleSelect(1, T.SRC_CYCLE)
  assert run_select(sel, 50, drive=False) == [None] * 50
  assert run_select(sel, 50, ready=False) == [None] * 50
  out = run_select(sel, 20, tag=0x11)
  assert out[:T.BURST_FRAMES] == [0xB1] * T.BURST_FRAMES and out[T.BURST_FRAMES:] == [None] * (20 - T.BURST_FRAMES)
  assert sel.confirmed and sel.bursts == 1 and sel.rebursts == 0


def test_default_mode_bursts_once_and_never_again():
  sel = T.TeleSelect()
  out = run_select(sel, 2000, tag=0x13)     # the tag disagrees the whole time
  assert out.count(0xB0) == T.BURST_FRAMES and sel.rebursts == 0


def test_reburst_when_the_tag_reverts():
  sel = T.TeleSelect(6, T.SRC_CYCLE)
  run_select(sel, 100, tag=0x06)
  assert sel.confirmed and sel.bursts == 1
  out = run_select(sel, 24, tag=0x10)        # EPS reset: tag mode 0
  assert out == [None] * 24                  # not before TAG_MISMATCH_S
  out = run_select(sel, 2, tag=0x10)
  assert 0xB6 in out and sel.rebursts == 1
  out = run_select(sel, 50, tag=0x16)        # back on mode 6
  assert all(x is None for x in out[T.BURST_FRAMES:]) and sel.confirmed


def test_no_reburst_on_a_stale_tag_or_while_disengaged():
  sel = T.TeleSelect(3, T.SRC_FIXED)
  run_select(sel, 10, tag=0x03)
  out = [sel.step(True, True, 0x00, False) for _ in range(500)]   # no new 0x6A5: unknown, not "reverted"
  assert out == [None] * 500
  out = run_select(sel, 500, drive=False, tag=0x00)
  assert out == [None] * 500


def test_bursts_are_rate_limited_capped_and_never_continuous():
  """A V11 EPS never shows the mode: re-bursts at most once a second, BURST_FRAMES long, then give up."""
  lines = []
  sel = T.TeleSelect(1, T.SRC_CYCLE)
  out = []
  for _ in range(100 * 60):
    out.append(sel.step(True, True, 0x03, True))
    lines += sel.logs
    sel.logs.clear()
  run = longest = 0
  for x in out:
    run = run + 1 if x is not None else 0
    longest = max(longest, run)
  assert longest == T.BURST_FRAMES
  for i in range(0, len(out) - 100):
    assert sum(x is not None for x in out[i:i + 100]) <= T.BURST_FRAMES
  assert sel.rebursts == T.MAX_REBURSTS and sel.gave_up
  assert sum(x is not None for x in out) == T.BURST_FRAMES * (1 + T.MAX_REBURSTS)
  assert any(x.startswith("EPS tele mode: giving up") for x in lines)


def test_disengage_mid_burst_cuts_it():
  sel = T.TeleSelect(5, T.SRC_FIXED)
  assert sel.step(True, True, None, False) == 0xB5
  assert sel.step(False, True, None, False) is None
  assert sel.burst_left == 0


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
    out.append((0x6A5, bytes(7) + bytes([0x10 | (self.eps_mode & 7)]), self.bus.pt))
    return out

  def step(self, lat, desired):
    dat, ok = super().step(lat, desired)
    # what the board and the EPS do with this frame
    if self.board and self.latch_on_drive and drive(dat) and dat[3] == 0 and honda_checksum_ok(dat):
      self.board_latched = True
    if drive(dat) and (dat[3] & 0xF8) == 0xB0 and self.eps_follows:
      self.eps_mode = dat[3] & 7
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


def test_multiplier_waits_for_the_ssv3_latch_then_bursts_then_codes():
  car = V12Car(accord(), code=3, v=8.0, tele_mode=1, tele_source="cycle")
  frames = collect(car, 30, lat=False) + collect(car, 400)
  d = [f for f in frames if drive(f)]
  first_code = next(i for i, f in enumerate(d) if (f[3] & 0xF8) == 0xA0)
  first_burst = next(i for i, f in enumerate(d) if (f[3] & 0xF8) == 0xB0)
  assert all(f[3] == 0 for f in d[:first_burst])                         # 0x00 until the latch is confirmed
  assert first_burst >= int(L.HOLD_S / 0.01) - 1                           # at least the 2 s hold
  assert [f[3] for f in d[first_burst:first_burst + T.BURST_FRAMES]] == [0xB1] * T.BURST_FRAMES
  assert first_code > first_burst and all(f[3] == 0xA3 for f in d[first_code:])
  assert car.board_latched and car.eps_mode == 1
  assert all(f[3] in (0x00, 0xA0) for f in frames if not drive(f))
  assert all(honda_checksum_ok(f) for f in frames)


def test_board_that_never_latches_keeps_1x_and_no_burst():
  car = V12Car(accord(), code=3, v=8.0, latch_on_drive=False, tele_mode=1, tele_source="cycle")
  frames = collect(car, 600)
  assert all(f[3] == 0 for f in frames) and car.mult.reason == M.SSV3_UNLATCHED


def test_no_board_codes_after_the_hold():
  car = V12Car(accord(), code=3, v=8.0, board=False)
  frames = collect(car, 400)
  d = [f[3] for f in frames if drive(f)]
  assert d[:int(L.HOLD_S / 0.01) - 1] == [0] * (int(L.HOLD_S / 0.01) - 1) and d[-1] == 0xA3
  assert d.count(0xB0) == T.BURST_FRAMES                                   # default: mode 0, the one initial burst


def test_no_files_is_mode_0_one_burst_per_drive():
  car = V12Car(accord(), code=None, v=8.0)
  frames = collect(car, 300) + collect(car, 50, lat=False) + collect(car, 1000)
  b3 = [f[3] for f in frames]
  assert b3.count(0xB0) == T.BURST_FRAMES and set(b3) == {0x00, 0xB0}


def test_eps_reset_reburst_and_logs():
  lines = []

  class Grab(logging.Handler):
    def emit(self, record):
      lines.append(record.getMessage())
  h = Grab()
  carlog.addHandler(h)
  try:
    car = V12Car(accord(), code=3, v=8.0, tele_mode=7, tele_source="cycle")
    collect(car, 400)
    assert car.eps_mode == 7
    car.eps_mode = 0                       # EPS reset: TELE_MODE zeroed
    frames = collect(car, 300)
  finally:
    carlog.removeHandler(h)
  assert sum(f[3] == 0xB7 for f in frames) == T.BURST_FRAMES and car.eps_mode == 7
  tl = [x for x in lines if x.startswith(("EPS tele", "SSV3"))]
  assert tl[0].startswith("EPS tele mode config: mode 7 (STATE), source cycle")
  assert any(x.startswith("SSV3 angle latch ready") for x in tl)
  assert sum(x.startswith("EPS tele burst: mode 7 (STATE), initial") for x in tl) == 1
  assert sum(x.startswith("EPS tele burst: mode 7 (STATE), reburst") for x in tl) == 1
  assert sum(x.startswith("EPS tele mode confirmed: tag mode 7") for x in tl) == 2


def test_v11_eps_ignores_the_select_and_rebursts_stay_bounded():
  car = V12Car(accord(), code=3, v=8.0, tele_mode=1, tele_source="cycle")
  car.eps_follows = False
  car.eps_mode = 3                          # V11: B7 bits 2:0 are the live code
  frames = collect(car, 100 * 40)
  b = [i for i, f in enumerate(frames) if (f[3] & 0xF8) == 0xB0]
  assert len(b) == T.BURST_FRAMES * (1 + T.MAX_REBURSTS)
  assert car.ci.CC.tele.gave_up
  # never more than BURST_FRAMES of 0xB0 in any second: the multiplier's FRESH is not kept alive by a select stream
  for i in range(len(frames) - 100):
    assert sum((f[3] & 0xF8) == 0xB0 for f in frames[i:i + 100]) <= T.BURST_FRAMES
