"""EPS firmware V13 on the T2F Accord: telemetry modes 8 / 9 on the 0xE4 byte-3 selector (meps/telemetry.py) and the opt-in
authority boost, the 0xC window (meps/boost.py): the selector range, the 0xC byte and the frame checksum / counter, mutual
exclusion with the 0xA0 | code multiplier, the >= every-150 ms stream, and the speed / angle gate with its hysteresis.

The car-path tests run the whole Accord angle-mode path (CarInterface, CarController, packer) and check every 0xE4 against
panda's own safety code (libsafety, profile 9), as test_eps_torque_mult.py does."""
from types import SimpleNamespace

import pytest

from opendbc.car import DT_CTRL
from opendbc.car.honda.hondacan import honda_checksum
from opendbc.car.honda.meps import boost as B
from opendbc.car.honda.meps import telemetry as T
from opendbc.car.honda.meps import torque_mult as M
from opendbc.car.honda.modified_eps import ModifiedEpsSettings
from opendbc.car.honda.tests.test_accord9g_angle_mode import accord
from opendbc.car.honda.tests.test_clarity_mode_switch import honda_checksum_ok
from opendbc.car.honda.tests.test_eps_torque_mult import MultCar, drive, seeded_checksum

HOLD_FRAMES = round(B.ENTER_HOLD_S / DT_CTRL)


# --- the telemetry selector: modes 8 and 9 ---

def test_selector_range_0_to_9():
  assert T.MAX_MODE == 9 and T.MODE_NAMES[8] == "RSTDISC" and T.MODE_NAMES[9] == "BOOST"
  assert [T.parse_mode(str(m)) for m in range(10)] == list(range(10))
  for bad in ("10", "a", "-1", "", " ", "9.0", None):
    assert T.parse_mode(bad) is None, bad
  assert [T.tele_byte3(m) for m in range(10)] == [0xB0 | m for m in range(10)]
  assert T.tele_byte3(10) == T.tele_byte3(-1) == 0xB0          # out of range = the firmware's clamp, mode 0
  assert all((T.tele_byte3(m) & T.TELE_GUARD_MASK) == T.TELE_GUARD for m in range(10))
  assert T.pick_drive_mode("8\n", True, "3") == (8, T.SRC_FIXED, None)
  assert T.pick_drive_mode("9", False, None) == (9, T.SRC_FIXED, None)


def test_modes_8_9_are_pin_only():
  assert 8 not in T.CYCLE_ORDER and 9 not in T.CYCLE_ORDER and sorted(T.CYCLE_ORDER) == list(range(8))


def test_tag_high_mode_bit():
  assert T.tag_mode(0x17) == 7 and T.tag_mode(0x90) == 8 and T.tag_mode(0x91) == 9 and T.tag_mode(0x11) == 1
  for m in range(8):
    assert T.tag(0x10 | m)["mode"] == m                        # V12 tags (bit 7 clear) decode as before
  d = T.tag(0xD8 | 1)
  assert d["mode"] == 9 and d["arm"] and d["engage"] and d["fresh"] and not d["mixen"]


def test_decode_mode_8_and_9():
  d8 = T.decode_6a5_v12(bytes([3, 1, 0, 0x7F, 0x0B, 0xB8, 2, 0x90]))
  assert d8["mode"] == 8 and d8["debounce"] == 3 and d8["r3_flag"] == 1 and d8["kick_disable"] == 0
  assert d8["tick_lo"] == 0x7F and d8["supply"] == 0x0BB8 and d8["brownout"] == 2
  d9 = T.decode_6a5_v12(bytes([3, 2, 0x0B, 3, 0x7F, 0xFF, 77, 0x91]))
  assert d9["mode"] == 9 and d9["boost_req"] == 3 and d9["boost_eff"] == 2 and d9["boost_state"] == 0x0B
  assert d9["code"] == 3 and d9["hold_limit"] == 0x7FFF and d9["mult_fresh"] == 77
  assert d9["req_a"] and d9["req_b"] and d9["eff_b"] and not d9["eff_a"]


def test_teleselect_confirms_mode_9_from_the_extended_tag():
  sel = T.TeleSelect(9, T.SRC_FIXED)
  out = [sel.step(True, True, 0x91, True) for _ in range(20)]
  assert out[:T.BURST_FRAMES] == [0xB9] * T.BURST_FRAMES and sel.confirmed and sel.rebursts == 0


def test_teleselect_mode_8_on_a_v12_tag_rebursts_then_gives_up():
  """A V12 EPS has no mode 8: its tag stays mode 0, the fork re-bursts (at most 1/s) and gives up."""
  sel = T.TeleSelect(8, T.SRC_FIXED)
  out = [sel.step(True, True, 0x10, True) for _ in range(int((T.MAX_REBURSTS + 3) / DT_CTRL))]
  assert out.count(0xB8) == T.BURST_FRAMES * (1 + T.MAX_REBURSTS) and sel.gave_up and not sel.confirmed


def test_configure_clamps():
  sel = T.TeleSelect(12, T.SRC_FIXED)
  assert sel.mode == 0
  sel.configure(9, T.SRC_FIXED)
  assert sel.mode == 9


# --- the boost: files and bytes ---

def test_boost_files_and_defaults():
  assert B.BOOST_FLAG == "/data/HondaEpsBoost"
  assert B.BOOST_MAX_SPEED_FLAG == "/data/HondaEpsBoostMaxSpeed" and B.BOOST_MAX_ANGLE_FLAG == "/data/HondaEpsBoostMaxAngle"
  assert B.BOOST_B_ARM_FLAG == "/data/HondaEpsBoostLeverBArmed" and B.BOOST_B_MAX_ANGLE_FLAG == "/data/HondaEpsBoostLeverBMaxAngle"
  s = ModifiedEpsSettings()
  assert s.boost_lever == 0 and s.boost_max_speed == B.DEFAULT_MAX_SPEED == 8.0 and s.boost_max_angle == B.DEFAULT_MAX_ANGLE == 90.0
  assert s.boost_b_armed is False and s.boost_b_max_angle == B.DEFAULT_B_MAX_ANGLE == 30.0


def test_parse():
  assert [B.parse_lever(t) for t in (None, "0", "1", "2\n", " 3 ", "4", "x", "-1", "")] == [0, 0, 1, 2, 3, 0, 0, 0, 0]
  assert B.parse_max_speed(None) == 8.0 and B.parse_max_speed("5") == 5.0 and B.parse_max_speed("99") == B.MAX_SPEED_CAP
  assert B.parse_max_speed("0") == B.parse_max_speed("-2") == B.parse_max_speed("nan") == B.parse_max_speed("x") == 8.0
  assert B.parse_max_angle(None) == 90.0 and B.parse_max_angle("40") == 40.0 and B.parse_max_angle("400") == B.MAX_ANGLE_CAP == 180.0
  assert B.parse_max_angle("inf") == 90.0
  assert B.parse_b_max_angle(None) == 30.0 and B.parse_b_max_angle("20") == 20.0 and B.parse_b_max_angle("90") == B.B_MAX_ANGLE_CAP == 45.0
  assert [B.parse_armed(t) for t in (None, "1", " 1\n", "0", "2", "yes", "")] == [False, True, True, False, False, False, False]


def test_boost_bytes_and_disjoint_guards():
  assert [B.boost_byte3(lv) for lv in range(4)] == [0xC0, 0xC1, 0xC2, 0xC3]
  for b3 in range(256):
    kinds = [(b3 & M.GUARD_MASK) == M.GUARD, (b3 & T.TELE_GUARD_MASK) == T.TELE_GUARD, B.is_boost_byte(b3)]
    assert sum(kinds) <= 1, hex(b3)


@pytest.mark.parametrize("lever", [1, 2, 3])
def test_boost_byte_checksum_counter(lever):
  """A real data byte: the packer's Honda checksum covers it (== the EPS's seeded form), the counter keeps advancing."""
  car = BoostCar(accord(), lever=lever, armed=True, v=3.0)
  frames = collect(car, 200, desired=3.0)
  assert any(f[3] == 0xC0 | lever for f in frames)
  assert all(len(f) == 5 and honda_checksum_ok(f) for f in frames)
  assert all((f[4] & 0xF) == seeded_checksum(f) == honda_checksum(0xE4, None, bytearray(f)) for f in frames)
  counters = [(f[4] >> 4) & 3 for f in frames]
  assert all(b == (a + 1) % 4 for a, b in zip(counters, counters[1:], strict=False))


# --- the boost gate, unit level ---

def gate(b, n=1, lever=1, lat=True, fault=False, ref=True, pressed=False, v=3.0, wheel=0.0, target=0.0, ready=True,
         mult=0, resets=0, max_speed=8.0, max_angle=90.0, drive=True, tele=None, armed=False, b_max_angle=30.0):
  """n frames through decide / commit / note_sent; returns the bytes sent. `tele` replaces the byte on those frame indexes."""
  out = []
  for i in range(n):
    b.decide(lever, lat, fault, ref, pressed, v, wheel, target, ssv3_ready=ready, mult_code=mult, reset_count=resets,
             max_speed=max_speed, max_angle=max_angle, b_armed=armed, b_max_angle=b_max_angle)
    b3 = b.commit(drive, 0x00, ready)
    if tele is not None and i in tele:
      b3 = 0xB1
    b.note_sent(drive, b3)
    out.append(b3)
  return out


def enter(b, **kw):
  out = gate(b, HOLD_FRAMES + 2, **kw)
  assert b.state == B.ON
  return out


def test_default_off_sends_nothing():
  b = B.Boost()
  assert gate(b, 500, lever=0) == [0x00] * 500 and not b.owns and b.reason == B.OFF


@pytest.mark.parametrize("lever", [1, 2])
def test_enters_after_the_hold_and_streams_every_drive_frame(lever):
  b = B.Boost()
  out = gate(b, HOLD_FRAMES + 200, lever=lever, armed=True)
  first = out.index(0xC0 | lever)
  assert first == HOLD_FRAMES - 1 and all(x == 0x00 for x in out[:first])
  assert out[first:] == [0xC0 | lever] * (len(out) - first)


def test_both_levers_b_joins_after_its_own_hold():
  b = B.Boost()
  out = gate(b, 3 * HOLD_FRAMES, lever=3, armed=True)
  first = out.index(0xC1)
  assert first == HOLD_FRAMES - 1 and out.index(0xC3) == first + HOLD_FRAMES
  assert set(out[first:first + HOLD_FRAMES]) == {0xC1} and set(out[first + HOLD_FRAMES:]) == {0xC3}


def test_lever_change_while_on():
  b = B.Boost()
  enter(b, lever=1)
  out = gate(b, HOLD_FRAMES + 2, lever=3, armed=True)
  assert out[0] == 0xC1 and out[-1] == 0xC3 and b.state == B.ON
  assert gate(b, 2, lever=1) == [0xC1, 0xC1] and b.state == B.ON          # dropping B: 0xC1 clears the x2 in V13


# --- Lever B: drive-gated (arm file) and its own, tighter angle corner ---

@pytest.mark.parametrize("lever", [2, 3])
def test_lever_b_unarmed_runs_as_lever_a_and_logs(lever):
  b = B.Boost()
  out = gate(b, 3 * HOLD_FRAMES, lever=lever, armed=False)
  assert 0xC1 in out and not any(x & 2 for x in out if B.is_boost_byte(x))
  assert b.requested == 1 and any("lever B not armed" in line for line in b.logs)
  n = sum("lever B not armed" in line for line in b.logs)
  gate(b, 50, lever=lever, armed=False)
  assert sum("lever B not armed" in line for line in b.logs) == n           # logged once per change, not per frame


def test_disarming_while_on_drops_b_at_once():
  b = B.Boost()
  gate(b, 3 * HOLD_FRAMES, lever=3, armed=True)
  assert b.stream_byte == 0xC3
  assert gate(b, 1, lever=3, armed=False) == [0xC1] and b.state == B.ON


def test_both_levers_b_leaves_its_corner_a_stays():
  b = B.Boost()
  gate(b, 3 * HOLD_FRAMES, lever=3, armed=True, wheel=10.0)
  out = gate(b, 20, lever=3, armed=True, wheel=50.0)                       # over B's 30 deg, inside A's 90
  assert out == [0xC1] * 20 and b.state == B.ON
  out = gate(b, HOLD_FRAMES - 1, lever=3, armed=True, wheel=27.0)          # not 5 deg inside B's limit: B stays off
  assert set(out) == {0xC1}
  out = gate(b, HOLD_FRAMES + 1, lever=3, armed=True, wheel=24.0)
  assert out[-1] == 0xC3
  out = gate(b, 1, lever=3, armed=True, wheel=95.0)                         # over A's limit: the whole boost leaves
  assert out == [0xC0] and b.state == B.CLEAR


def test_lever_b_alone_uses_its_own_limit():
  b = B.Boost()
  gate(b, 200, lever=2, armed=True, wheel=40.0)
  assert b.state == B.IDLE and b.reason == B.ANGLE
  enter(b, lever=2, armed=True, wheel=20.0)
  gate(b, 1, lever=2, armed=True, wheel=31.0)
  assert b.state == B.CLEAR


def test_stream_gap_stays_under_150ms_with_telemetry_bursts():
  b = B.Boost()
  enter(b)
  bursts = {i for k in range(0, 1000, 100) for i in range(k, k + T.BURST_FRAMES)}   # a 4-frame burst every second
  out = gate(b, 1000, tele=bursts)
  assert out.count(0xB1) == len(bursts)
  assert b.max_gap_s <= T.BURST_FRAMES * DT_CTRL + 1e-6 < B.STREAM_MAX_GAP_S


def test_gate_out_clears_then_releases_then_hands_back():
  b = B.Boost()
  enter(b, lever=2, armed=True)
  out = gate(b, 10, lever=2, armed=True, v=8.5)           # over the speed limit: out at once
  assert out[:B.CLEAR_FRAMES + B.RELEASE_FRAMES] == [0xC0] * B.CLEAR_FRAMES + [0x00] * B.RELEASE_FRAMES
  assert b.state == B.IDLE and not b.owns and b.reason == B.SPEED


def test_clear_repeats_when_a_burst_took_its_frame():
  b = B.Boost()
  enter(b)
  out = gate(b, 8, v=9.0, tele={0, 1})
  assert out[:2] == [0xB1, 0xB1] and out[2:2 + B.CLEAR_FRAMES] == [0xC0] * B.CLEAR_FRAMES and out[2 + B.CLEAR_FRAMES] == 0x00


def test_clear_waits_for_a_ready_drive_frame_and_holds_the_multiplier():
  b = B.Boost()
  enter(b)
  out = gate(b, 50, lat=False, drive=False)              # disengage: STANDBY frames carry the multiplier's 0x00
  assert out == [0x00] * 50 and b.state == B.CLEAR and b.owns
  out = gate(b, 20, ready=False)                          # SSV3 latch not confirmed: still nothing but 0x00
  assert b.state == B.CLEAR and b.owns
  out = gate(b, 10, v=20.0)
  assert out[:B.CLEAR_FRAMES + 1] == [0xC0] * B.CLEAR_FRAMES + [0x00] and b.state == B.IDLE


@pytest.mark.parametrize("kw, reason", [
  (dict(lever=0), B.OFF), (dict(lat=False), B.NOT_STEERING), (dict(ready=False), B.SSV3_UNLATCHED),
  (dict(fault=True), B.STEER_FAULT), (dict(ref=False), B.REF_UNLATCHED), (dict(ref=None), B.REF_UNLATCHED),
  (dict(pressed=True), B.OVERRIDE), (dict(v=8.01), B.SPEED), (dict(wheel=-90.5), B.ANGLE), (dict(target=91.0), B.ANGLE),
])
def test_every_interlock_blocks_entry_and_forces_exit(kw, reason):
  b = B.Boost()
  assert all(x == 0x00 for x in gate(b, 300, **kw)) and b.state == B.IDLE and b.reason == reason
  b = B.Boost()
  enter(b)
  gate(b, 1, **kw)
  assert b.state == B.CLEAR and b.reason == reason


def test_eps_reset_holds_the_boost_off():
  b = B.Boost()
  enter(b, resets=0)
  gate(b, 1, resets=1)
  assert b.state == B.CLEAR and b.reason == B.EPS_RESET
  out = gate(b, round(B.RESET_HOLDOFF_S / DT_CTRL) - 10, resets=1)
  assert not any(x & 0x3 and B.is_boost_byte(x) for x in out) and b.reason == B.EPS_RESET
  gate(b, 10 + HOLD_FRAMES + 2, resets=1)
  assert b.state == B.ON


def test_a_multiplier_code_blocks_entry_only():
  b = B.Boost()
  assert gate(b, 300, mult=3) == [0x00] * 300 and b.reason == B.MULT_ACTIVE
  enter(b)
  gate(b, 5, mult=3)                                       # the multiplier cannot be sending while the boost owns byte 3
  assert b.state == B.ON


def test_speed_hysteresis_no_chatter():
  """Leave at > 8 m/s, come back only at <= 7.5 m/s held ENTER_HOLD_S: a speed dithering 7.6-8.2 m/s toggles at most once."""
  b = B.Boost()
  enter(b, v=7.0)
  states = []
  for i in range(1000):
    v = 7.6 + 0.6 * ((i // 7) % 2)
    gate(b, 1, v=v)
    states.append(b.state == B.ON)
  assert sum(1 for a, c in zip(states, states[1:], strict=False) if a and not c) == 1 and not states[-1]
  out = gate(b, HOLD_FRAMES - 1, v=7.5)
  assert b.state == B.IDLE and 0xC1 not in out
  gate(b, 2, v=7.5)
  assert b.state == B.ON


def test_angle_hysteresis_and_brief_dips_restart_the_hold():
  b = B.Boost()
  kw = dict(max_angle=30.0)
  enter(b, wheel=10.0, **kw)
  gate(b, 1, wheel=30.5, **kw)
  assert b.state == B.CLEAR
  gate(b, 200, wheel=27.0, **kw)                           # inside the limit but not 5 deg inside it
  assert b.state == B.IDLE and b.reason == B.ANGLE
  for _ in range(5):                                       # every short excursion restarts the 0.3 s hold
    gate(b, HOLD_FRAMES - 5, wheel=24.0, **kw)
    gate(b, 1, wheel=26.0, **kw)
  assert b.state == B.IDLE
  gate(b, HOLD_FRAMES + 1, wheel=24.0, **kw)
  assert b.state == B.ON


def test_lever_a_default_holds_a_large_turn():
  b = B.Boost()
  enter(b, wheel=80.0)
  assert gate(b, 100, wheel=85.0) == [0xC1] * 100


def test_limits_follow_the_files_and_are_capped():
  b = B.Boost()
  assert all(x == 0 for x in gate(b, 100, v=9.0, max_speed=10.0)[:HOLD_FRAMES - 1]) and b.state == B.ON
  b = B.Boost()
  gate(b, 100, v=12.5, max_speed=50.0)                      # the cap: 12 m/s whatever the file says
  assert b.max_speed == B.MAX_SPEED_CAP and b.state == B.IDLE
  b = B.Boost()
  gate(b, 100, wheel=181.0, max_angle=999.0)
  assert b.max_angle == B.MAX_ANGLE_CAP and b.state == B.IDLE
  b = B.Boost()
  gate(b, 100, lever=2, armed=True, wheel=46.0, b_max_angle=90.0)
  assert b.b_max_angle == B.B_MAX_ANGLE_CAP and b.state == B.IDLE


def test_non_finite_inputs_fail_closed():
  b = B.Boost()
  gate(b, 100, v=float("nan"))
  assert b.state == B.IDLE
  enter(b)
  gate(b, 1, wheel=float("inf"))
  assert b.state == B.CLEAR


# --- the car path ---

class BoostCar(MultCar):
  """MultCar with the boost files and a V13 EPS behind the bus: it latches the boost request from 0xC frames and the
  multiplier code from 0xA0 | code / 0x00, as build_v13_boost_t2f.py's CAVE_HEXT does."""
  def __init__(self, ci, lever=0, code=None, max_speed=8.0, max_angle=90.0, mult_min_speed=0.0, armed=False, **kw):
    self.lever, self.max_speed, self.max_angle, self.code_req, self.mult_min = lever, max_speed, max_angle, code, mult_min_speed
    self.armed = armed
    self.pressed = False
    self.boost_req = 0
    self.staged = 0
    super().__init__(ci, code=code, min_speed=mult_min_speed, **kw)

  def set(self, code, scale, dwell=True, min_speed=0.0):
    lever, ms, ma = getattr(self, "lever", 0), getattr(self, "max_speed", 8.0), getattr(self, "max_angle", 90.0)
    armed = getattr(self, "armed", False)
    self.ci.CC.modified_eps_settings = SimpleNamespace(current=lambda: ModifiedEpsSettings(
      dwell_limit=dwell, torque_mult_code=code, mult_lat_scale=scale, mult_min_speed=min_speed, boost_lever=lever,
      boost_max_speed=ms, boost_max_angle=ma, boost_b_armed=armed))

  def configure(self, lever=None, code="keep", min_speed=None):
    if lever is not None:
      self.lever = lever
    if code != "keep":
      self.code_req = code
    if min_speed is not None:
      self.mult_min = min_speed
    self.set(self.code_req, 1.0, min_speed=self.mult_min)

  def step(self, lat, desired):
    dat, ok = super().step(lat, desired)
    if drive(dat):
      b3 = dat[3]
      if b3 == 0:
        self.staged = 0
      elif (b3 & 0xF8) == 0xA0:
        self.staged = b3 & 7
      elif B.is_boost_byte(b3):
        self.boost_req = b3 & 3
    return dat, ok


def collect(car, n, lat=True, desired=3.0):
  out = []
  for _ in range(n):
    dat, ok = car.step(lat, desired)
    assert ok, dat.hex()
    car.wheel = desired if drive(dat) else car.wheel
    out.append(dat)
  return out


def test_only_the_t2f_accord_has_it_and_lever_0_is_byte_identical():
  assert accord().CC.boost is not None and accord(angle=False).CC.boost is None

  def run(has_boost):
    car = BoostCar(accord(), lever=0, code=3, v=3.0)
    if not has_boost:
      car.ci.CC.boost = None
    frames = []
    for i in range(400):
      car.set_speed(3.0 if i < 200 else 9.0)
      dat, ok = car.step(20 <= i < 380, 5.0)
      assert ok
      frames.append(dat)
    return frames
  assert run(True) == run(False)


def test_boost_owns_low_speed_and_never_overlaps_the_multiplier():
  """Multiplier code 3 above 6 m/s, boost lever 3 below 8 m/s: a slow-fast-slow drive. Between a boost stream and the next
  code there is the 0xC0 clear and a 0x00 release; between a code and the next boost byte there is a 0x00 release."""
  car = BoostCar(accord(), lever=3, armed=True, code=3, mult_min_speed=6.0, v=3.0)
  frames = []
  for v, n in ((3.0, 150), (10.0, 200), (4.0, 200), (10.0, 150)):
    car.set_speed(v)
    frames += collect(car, n)
  d = [f[3] for f in frames if drive(f)]
  assert 0xC3 in d and 0xA3 in d
  seq = [x for i, x in enumerate(d) if i == 0 or x != d[i - 1]]   # run-length collapsed
  for i, x in enumerate(seq):
    if x == 0xC3:
      nxt = seq[i + 1:]
      a = next((j for j, y in enumerate(nxt) if (y & 0xF8) == 0xA0 and y & 7), None)
      if a is not None:
        assert nxt[:a] == [0xC0, 0x00], [hex(y) for y in nxt[:a + 1]]
    if (x & 0xF8) == 0xA0 and x & 7:
      nxt = seq[i + 1:]
      c = next((j for j, y in enumerate(nxt) if B.is_boost_byte(y) and y & 3), None)
      if c is not None:
        assert 0x00 in nxt[:c]
  assert car.mult.code == 0 or car.ci.CC.boost.state == B.IDLE


def test_boost_low_speed_only_and_off_when_disengaged():
  car = BoostCar(accord(), lever=1, v=3.0)
  frames = collect(car, 100, lat=False) + collect(car, 200)
  assert all(f[3] == 0 for f in frames if not drive(f))
  assert sum(f[3] == 0xC1 for f in frames) >= 200 - HOLD_FRAMES - 2 and car.boost_req == 1
  frames = collect(car, 50, lat=False)
  assert all(f[3] in (0x00,) for f in frames)                       # STANDBY: never a boost byte
  frames = collect(car, 50)
  d = [f[3] for f in frames if drive(f)]
  assert d[:B.CLEAR_FRAMES + 1] == [0xC0] * B.CLEAR_FRAMES + [0x00]     # the deferred clear on the next engage
  car.set_speed(12.0)
  car.configure()
  frames = collect(car, 200)
  assert not any(B.is_boost_byte(f[3]) and f[3] & 3 for f in frames[B.CLEAR_FRAMES + 2:])


def test_large_angle_drops_lever_b_but_lever_a_holds_the_turn():
  car = BoostCar(accord(), lever=2, armed=True, v=3.0)
  collect(car, HOLD_FRAMES + 20)
  assert car.ci.CC.boost.state == B.ON
  frames = collect(car, 30, desired=45.0)                      # over Lever B's 30 deg: out at once
  assert frames[0][3] == 0xC0 and car.ci.CC.boost.reason == B.ANGLE and car.boost_req == 0
  car = BoostCar(accord(), lever=1, v=3.0)
  collect(car, HOLD_FRAMES + 20, desired=5.0)
  frames = collect(car, 30, desired=45.0)
  assert all(f[3] == 0xC1 for f in frames) and car.ci.CC.boost.state == B.ON


def test_lever_b_file_without_arm_never_sends_the_b_bit():
  car = BoostCar(accord(), lever=3, armed=False, v=3.0)
  frames = collect(car, 300)
  assert any(f[3] == 0xC1 for f in frames) and not any(B.is_boost_byte(f[3]) and f[3] & 2 for f in frames)


def test_lever_b_clear_releases_a_staged_x2():
  """After a Lever-B stream the fork sends 0xC0 (request cleared) then 0x00 (multiplier released) before anything else."""
  car = BoostCar(accord(), lever=2, armed=True, v=3.0)
  collect(car, HOLD_FRAMES + 20)
  car.staged = 3                                               # what the V13 arbiter stages while Lever B is in effect
  car.configure(lever=0)
  frames = collect(car, 10)
  assert [f[3] for f in frames[:B.CLEAR_FRAMES + 1]] == [0xC0] * B.CLEAR_FRAMES + [0x00]
  assert car.boost_req == 0 and car.staged == 0


def test_carlog_lines(caplog):
  import logging
  from opendbc.car.carlog import carlog
  carlog.addHandler(caplog.handler)
  try:
    with caplog.at_level(logging.WARNING, logger=carlog.name):
      car = BoostCar(accord(), lever=1, v=3.0)
      collect(car, HOLD_FRAMES + 150)
      car.set_speed(9.0)
      collect(car, 10)
  finally:
    carlog.removeHandler(caplog.handler)
  text = "\n".join(r.getMessage() for r in caplog.records)
  assert "EPS boost config: lever 1 (runs 1), B armed 0, max speed 8 m/s, max angle A 90 deg / B 30 deg" in text
  assert "EPS boost on: lever 1" in text and "EPS boost off: reason speed" in text and "EPS boost cleared" in text
