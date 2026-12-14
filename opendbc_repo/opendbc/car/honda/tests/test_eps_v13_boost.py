"""EPS firmware V13-BOOST on the T2F Accord, per the fork interface spec 2026-12-13 (authoritative): the 0xE4 data[3]
whitelist and checksum, the per-frame priority scheduler (mode select > boost 0xC1 stream > 0xC0 clear > 0x00), the gates
(lateral, REF_LATCHED, LOOP_RUNNING, no override, speed / 40 deg angle window), Lever B never sent, the 0x6A5 mode 8 / 9
decode with the derate counter, and the mode-9 alerts (REQ != sent, REQ without EFF > 25 ms, MULT == 3 -> stop).

The car-path tests run the whole Accord angle-mode path (CarInterface, CarController, packer) with a V13-BOOST EPS model on
the bus (0x6A5 mode 9 frames from what it heard), and check every 0xE4 against panda's own safety code (libsafety,
profile 9)."""
import logging

import pytest

from opendbc.car import DT_CTRL
from opendbc.car.carlog import carlog
from opendbc.car.honda import hondacan
from opendbc.car.honda.hondacan import honda_checksum
from opendbc.car.honda.meps import boost as B
from opendbc.car.honda.meps import telemetry as T
from opendbc.car.honda.modified_eps import ModifiedEpsSettings
from opendbc.car.honda.tests.test_accord9g_angle_mode import accord
from opendbc.car.honda.tests.test_clarity_mode_switch import honda_checksum_ok
from opendbc.car.honda.tests.test_eps_torque_mult import MultCar, drive, seeded_checksum
from opendbc.car.honda.tests.test_rdx_angle_mode import LIN, lin_frame
from types import SimpleNamespace

HOLD_FRAMES = round(B.ENTER_HOLD_S / DT_CTRL)
ALLOWED = {0x00, 0xC0, 0xC1} | {0xB0 | m for m in range(10)}


# --- 0x6A5 decode: modes 8 and 9 ---

def test_selector_range_0_to_11():
  # V15-CHOPSRC (2026-12-14) added modes 10 / 11 (0xBA / 0xBB); 12+ is still the firmware's clamp to mode 0
  assert T.MAX_MODE == 11 and T.MODE_NAMES[8] == "RSTDISC" and T.MODE_NAMES[9] == "BOOST" and T.MODE_NAMES[10] == "CHOP-I"
  assert [T.tele_byte3(m) for m in range(12)] == [0xB0 | m for m in range(12)]
  assert T.tele_byte3(12) == T.tele_byte3(-1) == 0xB0          # out of range = the firmware's clamp, mode 0
  assert T.pick_drive_mode("8\n", True, "3") == (8, T.SRC_FIXED, None)
  assert T.pick_drive_mode("9", False, None) == (9, T.SRC_FIXED, None)
  assert 8 not in T.CYCLE_ORDER and 9 not in T.CYCLE_ORDER


def test_tag_decode_per_spec():
  # mode = (b7 & 7) | ((b7 >> 7) & 1) << 3; arm bit 3, engage 4, mixen 5, mfresh 6
  for b7 in range(256):
    d = T.tag(b7)
    assert d["mode"] == (b7 & 7) | ((b7 >> 7) & 1) << 3
    assert (d["arm"], d["engage"], d["mixen"], d["mfresh"]) == tuple(bool((b7 >> k) & 1) for k in (3, 4, 5, 6))
  assert T.tag_mode(0x90) == 8 and T.tag_mode(0x91) == 9 and T.tag_mode(0x17) == 7


def test_decode_mode_8_and_9():
  d8 = T.decode_6a5_v12(bytes([3, 1, 0, 0x7F, 0x0B, 0xB8, 2, 0x90]))
  assert d8["mode"] == 8 and d8["uv_debounce"] == 3 and d8["r3_trip"] == 1 and d8["wdt_kick_disable"] == 0
  assert d8["tick_lo"] == 0x7F and d8["supply_adc"] == 0x0BB8 and d8["brownout"] == 2
  d9 = T.decode_6a5_v12(bytes([1, 1, 0x05, 0, 0x7F, 0xFF, 77, 0x91]))
  assert d9["mode"] == 9 and d9["req"] == 1 and d9["eff"] == 1 and d9["state"] == 0x05 and d9["mult"] == 0
  assert d9["derate"] == 0x7FFF and d9["derate_torque"] == 3839 and d9["mfresh_count"] == 77
  d9 = T.decode_6a5_v12(bytes([0, 0, 0, 3, 0xFF, 0xFE, 0, 0xD9]))
  assert d9["derate"] == -2 and d9["mult"] == 3 and d9["mfresh"] and d9["arm"]            # s16, high byte first


def test_derate_counter_to_torque():
  assert T.derate_torque(T.DERATE_FULL) == 3839 and T.derate_torque(T.DERATE_FLOOR) == 1996
  assert T.derate_ceiling(T.DERATE_FULL) == 0x5447
  ts = [T.derate_torque(c) for c in range(T.DERATE_FLOOR, T.DERATE_FULL + 1, 97)]
  assert ts == sorted(ts)


# --- files, defaults, bytes ---

def test_boost_files_and_defaults():
  assert B.BOOST_FLAG == "/data/HondaEpsBoost"
  assert B.BOOST_MAX_SPEED_FLAG == "/data/HondaEpsBoostMaxSpeed" and B.BOOST_MAX_ANGLE_FLAG == "/data/HondaEpsBoostMaxAngle"
  s = ModifiedEpsSettings()
  assert s.boost_lever == 0 and s.boost_max_speed == B.DEFAULT_MAX_SPEED == 8.0
  assert s.boost_max_angle == B.DEFAULT_MAX_ANGLE == 175.0                     # V14 handoff item 4: widened from 40 deg
  assert s.boost_b_max_angle == B.DEFAULT_B_MAX_ANGLE == 30.0 and s.boost_b_armed is False
  assert B.LEVER_B_CLEARED is False and B.CLEAR_FRAMES in (2, 3)


def test_parse():
  assert [B.parse_lever(t) for t in (None, "0", "1", "2\n", " 3 ", "4", "x", "-1", "")] == [0, 0, 1, 2, 3, 0, 0, 0, 0]
  assert B.parse_max_speed(None) == 8.0 and B.parse_max_speed("5") == 5.0 and B.parse_max_speed("99") == B.MAX_SPEED_CAP
  assert B.parse_max_speed("0") == B.parse_max_speed("-2") == B.parse_max_speed("nan") == B.parse_max_speed("x") == 8.0
  assert B.parse_max_angle(None) == 175.0 and B.parse_max_angle("30") == 30.0 and B.parse_max_angle("400") == B.MAX_ANGLE_CAP
  assert B.parse_max_angle("inf") == 175.0


def test_schedule_priority():
  assert B.schedule_byte3(True, 0xB9, 0xC1) == 0xB9            # a select first; it does not interrupt the boost
  assert B.schedule_byte3(True, None, 0xC1) == 0xC1
  assert B.schedule_byte3(True, None, 0xC0) == 0xC0
  assert B.schedule_byte3(True, None, None) == 0x00
  assert B.schedule_byte3(False, 0xB8, 0xC1) == 0x00           # not a ready DRIVE frame: 0x00 only


def test_data3_is_set_in_the_packer_before_the_checksum():
  """hondacan builds the frame with byte 3 as a packer signal: the checksum covers it (== the EPS's seeded form)."""
  ci = accord()
  for b3 in sorted(ALLOWED):
    _, dat, _ = hondacan.create_steering_control(ci.CC.packer, ci.CC.CAN, -123, True, False, v3_byte2=0x4C, v3_byte3=b3)
    dat = bytes(dat)
    assert dat[3] == b3 and honda_checksum_ok(dat) and (dat[4] & 0xF) == seeded_checksum(dat)
    assert (dat[4] & 0xF) == honda_checksum(0xE4, None, bytearray(dat))


# --- the boost gate, unit level ---

def gate(b, n=1, lever=1, lat=True, fault=False, ref=True, loop=True, pressed=False, v=3.0, wheel=0.0, target=0.0,
         ready=True, resets=0, max_speed=8.0, max_angle=40.0, drive=True, select=None, armed=False):
  """n frames through decide / commit / schedule / note_sent; returns the bytes sent. `select` = frame indexes a mode select
  (0xB9) takes."""
  out = []
  for i in range(n):
    b.decide(lever, lat, fault, ref, pressed, v, wheel, target, ssv3_ready=ready, reset_count=resets,
             max_speed=max_speed, max_angle=max_angle, b_armed=armed, loop_running=loop)
    sel = 0xB9 if select is not None and i in select else None
    b3 = B.schedule_byte3(drive and ready, sel, b.commit(drive, ready))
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


def test_enters_after_the_hold_and_streams_0xc1_every_frame():
  b = B.Boost()
  out = gate(b, HOLD_FRAMES + 200)
  first = out.index(0xC1)
  assert first == HOLD_FRAMES - 1 and all(x == 0x00 for x in out[:first])
  assert out[first:] == [0xC1] * (len(out) - first)


@pytest.mark.parametrize("lever", [2, 3])
@pytest.mark.parametrize("armed", [False, True])
def test_lever_b_is_never_sent(lever, armed):
  """Lever B is not cleared: 2 / 3 run as Lever A whatever the arm file says, logged once."""
  b = B.Boost()
  out = gate(b, 3 * HOLD_FRAMES, lever=lever, armed=armed)
  assert 0xC1 in out and set(out) <= {0x00, 0xC1} and b.requested == 1
  n = sum("Lever B not cleared" in line for line in b.logs)
  assert n == 1
  gate(b, 50, lever=lever, armed=armed)
  assert sum("Lever B not cleared" in line for line in b.logs) == n


def test_a_select_does_not_interrupt_the_stream():
  b = B.Boost()
  enter(b)
  out = gate(b, 1000, select=set(range(0, 1000, 10)))           # a select every 100 ms (the spec's maximum)
  assert out.count(0xB9) == 100 and b.state == B.ON
  assert b.max_gap_s <= DT_CTRL + 1e-6 < B.STREAM_MAX_GAP_S


def test_gate_out_sends_0xc0_clear_then_0x00():
  b = B.Boost()
  enter(b)
  out = gate(b, 10, v=8.5)                                    # over the speed limit: out at once
  assert out == [0xC0] * B.CLEAR_FRAMES + [0x00] * (10 - B.CLEAR_FRAMES)
  assert b.state == B.IDLE and not b.owns and b.reason == B.SPEED and b.last_c_sent == 0xC0


def test_clear_repeats_when_a_select_took_its_frame():
  b = B.Boost()
  enter(b)
  out = gate(b, 8, v=9.0, select={0, 1})
  assert out[:2] == [0xB9, 0xB9] and out[2:2 + B.CLEAR_FRAMES] == [0xC0] * B.CLEAR_FRAMES and out[2 + B.CLEAR_FRAMES] == 0x00


def test_clear_waits_for_a_ready_drive_frame():
  b = B.Boost()
  enter(b)
  out = gate(b, 50, lat=False, drive=False)              # disengage: STANDBY frames carry 0x00 only
  assert out == [0x00] * 50 and b.state == B.CLEAR
  gate(b, 20, ready=False)                                # SSV3 latch not confirmed: still nothing but 0x00
  assert b.state == B.CLEAR
  out = gate(b, 10, v=20.0)
  assert out[:B.CLEAR_FRAMES + 1] == [0xC0] * B.CLEAR_FRAMES + [0x00] and b.state == B.IDLE


@pytest.mark.parametrize("kw, reason", [
  (dict(lever=0), B.OFF), (dict(lat=False), B.NOT_STEERING), (dict(ready=False), B.SSV3_UNLATCHED),
  (dict(fault=True), B.STEER_FAULT), (dict(ref=False), B.REF_UNLATCHED), (dict(ref=None), B.REF_UNLATCHED),
  (dict(loop=False), B.LOOP_STOPPED), (dict(loop=None), B.LOOP_STOPPED),
  (dict(pressed=True), B.OVERRIDE), (dict(v=8.01), B.SPEED), (dict(wheel=-40.5), B.ANGLE), (dict(target=41.0), B.ANGLE),
])
def test_every_gate_blocks_entry_and_forces_exit(kw, reason):
  b = B.Boost()
  assert all(x == 0x00 for x in gate(b, 300, **kw)) and b.state == B.IDLE and b.reason == reason
  b = B.Boost()
  enter(b)
  out = gate(b, 1, **kw)
  assert b.state == B.CLEAR and b.reason == reason
  if kw.get("lat", True) and kw.get("ready", True):
    assert out == [0xC0]


def test_default_angle_window_is_40_deg():
  b = B.Boost()
  gate(b, 200, wheel=36.0)                                    # inside 40 but not 5 deg inside: no entry
  assert b.state == B.IDLE and b.reason == B.ANGLE
  enter(b, wheel=34.0)
  assert gate(b, 50, wheel=39.9) == [0xC1] * 50
  assert gate(b, 1, wheel=40.1) == [0xC0]


def test_eps_reset_holds_the_boost_off_and_forgets_the_request():
  b = B.Boost()
  enter(b, resets=0)
  assert b.last_c_sent == 0xC1
  gate(b, 1, resets=1)
  assert b.state == B.CLEAR and b.reason == B.EPS_RESET
  out = gate(b, round(B.RESET_HOLDOFF_S / DT_CTRL) - 10, resets=1)
  assert not any(x == 0xC1 for x in out) and b.reason == B.EPS_RESET
  gate(b, 10 + HOLD_FRAMES + 2, resets=1)
  assert b.state == B.ON


def test_speed_hysteresis_no_chatter():
  """Leave at > 8 m/s, come back only at <= 7.5 m/s held ENTER_HOLD_S: a speed dithering 7.6-8.2 m/s toggles at most once."""
  b = B.Boost()
  enter(b, v=7.0)
  states = []
  for i in range(1000):
    gate(b, 1, v=7.6 + 0.6 * ((i // 7) % 2))
    states.append(b.state == B.ON)
  assert sum(1 for a, c in zip(states, states[1:], strict=False) if a and not c) == 1 and not states[-1]
  out = gate(b, HOLD_FRAMES - 1, v=7.5)
  assert b.state == B.IDLE and 0xC1 not in out
  gate(b, 2, v=7.5)
  assert b.state == B.ON


def test_limits_follow_the_files_and_are_capped():
  b = B.Boost()
  gate(b, 100, v=9.0, max_speed=10.0)
  assert b.state == B.ON
  b = B.Boost()
  gate(b, 100, v=12.5, max_speed=50.0)                      # the cap: 12 m/s whatever the file says
  assert b.max_speed == B.MAX_SPEED_CAP and b.state == B.IDLE
  b = B.Boost()
  gate(b, 100, wheel=80.0, max_angle=90.0)
  assert b.state == B.ON
  b = B.Boost()
  gate(b, 100, wheel=181.0, max_angle=999.0)
  assert b.max_angle == B.MAX_ANGLE_CAP and b.state == B.IDLE


def test_non_finite_inputs_fail_closed():
  b = B.Boost()
  gate(b, 100, v=float("nan"))
  assert b.state == B.IDLE
  enter(b)
  gate(b, 1, wheel=float("inf"))
  assert b.state == B.CLEAR


def test_fault_stop_is_immediate_and_latched_for_the_drive():
  b = B.Boost()
  enter(b)
  b.fault_stop("test")
  assert gate(b, 400) == [0xC0] * B.CLEAR_FRAMES + [0x00] * (400 - B.CLEAR_FRAMES)
  assert b.state == B.IDLE and b.reason == B.FAULT_LATCHED and any("FAULT STOP" in x for x in b.logs)


# --- mode 9 monitor ---

def m9(req=0, eff=0, mult=0, derate=0x7FFF, mode=9):
  b7 = 0x10 | (mode & 7) | ((mode >> 3) & 1) << 7
  return bytes([req, eff, req | eff << 2, mult]) + (derate & 0xFFFF).to_bytes(2, "big") + bytes([0, b7])


def feed(mon, frames, last_c, t0=0, dt_ms=4):
  for i, f in enumerate(frames):
    mon.frame(t0 + i * dt_ms * 1_000_000, f, last_c)
  return t0 + len(frames) * dt_ms * 1_000_000


def test_mode9_req_mismatch_alert():
  mon = B.Mode9Monitor()
  feed(mon, [m9(req=1, eff=1)] * 50, 0xC1)
  assert not mon.logs and not mon.counts["req_mismatch"]
  feed(mon, [m9()] * 10, 0xC1)                                    # 40 ms: under REQ_MISMATCH_S
  assert not mon.logs
  feed(mon, [m9()] * 30, 0xC1, t0=10**9)
  assert mon.counts["req_mismatch"] == 1 and any("req mismatch" in x and "not arriving" in x for x in mon.logs)
  mon = B.Mode9Monitor()
  feed(mon, [m9()] * 100, None)                                   # nothing sent yet: REQ 0 is right
  feed(mon, [m9()] * 100, 0xC0)
  assert not mon.logs


def test_mode9_req_without_eff_over_25ms():
  mon = B.Mode9Monitor()
  feed(mon, [m9(req=1)] * 6 + [m9(req=1, eff=1)] * 20, 0xC1)      # 24 ms debounce in: fine
  assert not mon.logs
  feed(mon, [m9(req=1)] * 8, 0xC1, t0=10**9)                       # 28 ms
  assert mon.counts["req_no_eff"] == 1 and any("firmware gate is blocking" in x for x in mon.logs)
  feed(mon, [m9(req=1)] * 50, 0xC1, t0=2 * 10**9)                  # the same episode: counted once
  assert mon.counts["req_no_eff"] == 1
  feed(mon, [m9(req=1, eff=1)] + [m9(req=1)] * 8, 0xC1, t0=3 * 10**9)   # EFF came, then dropped again: a new one
  assert mon.counts["req_no_eff"] == 2


def test_mode9_mult3_without_lever_b_stops():
  mon = B.Mode9Monitor()
  feed(mon, [m9(req=1, eff=1, mult=0)] * 20, 0xC1)
  assert not mon.stop
  feed(mon, [m9(req=1, eff=1, mult=3)], 0xC1)
  assert mon.stop and mon.errors and "MULT 3" in mon.errors[0]
  mon = B.Mode9Monitor()
  feed(mon, [m9(mult=3)], None)                                    # nothing sent at all: still a stop
  assert mon.stop


def test_mode9_monitor_ignores_other_modes():
  mon = B.Mode9Monitor()
  feed(mon, [m9(req=0, eff=0, mult=3, mode=m) for m in range(9)] * 20, 0xC1)
  assert not mon.stop and not mon.logs and not mon.errors


# --- the car path: a V13-BOOST EPS behind the bus ---

class BoostCar(MultCar):
  """MultCar with the boost files and a V13-BOOST EPS model: it latches REQ from 0xC frames (0x00 does not clear it),
  EFF follows REQ after ~24 ms, the telemetry mode from 0xB0-0xB9, and sends one 0x6A5 per frame in its mode."""
  def __init__(self, ci, lever=0, max_speed=8.0, max_angle=40.0, eps_mode=9, tele_mode=None, **kw):
    self.lever, self.max_speed, self.max_angle = lever, max_speed, max_angle
    self.tele_mode = tele_mode
    self.pressed = False
    self.loop = 1
    self.req = self.eff = self.req_frames = 0
    self.eps_mult = 0
    self.eps_mode = eps_mode
    super().__init__(ci, tele=tele_mode is not None, **kw)

  def set(self, code, scale, dwell=True, min_speed=0.0):
    lever, ms, ma = getattr(self, "lever", 0), getattr(self, "max_speed", 8.0), getattr(self, "max_angle", 40.0)
    tm = getattr(self, "tele_mode", None)
    self.ci.CC.modified_eps_settings = SimpleNamespace(current=lambda: ModifiedEpsSettings(
      dwell_limit=dwell, torque_mult_code=code, mult_lat_scale=scale, mult_min_speed=min_speed, boost_lever=lever,
      boost_max_speed=ms, boost_max_angle=ma, tele_mode=tm or 0, tele_source="fixed" if tm is not None else "default"))

  def configure(self, lever=None):
    if lever is not None:
      self.lever = lever
    self.set(None, 1.0)

  def frames(self):
    out = [f for f in super().frames() if f[0] != LIN]
    out.append((LIN, lin_frame(self.wheel, 0.97 * self.wheel, self.k % 4, loop=self.loop, ref_latched=self.ref_latched),
                self.bus.pt))
    m = self.eps_mode
    b7 = 0x10 | (m & 7) | ((m >> 3) & 1) << 7
    if m == 9:
      body = bytes([self.req, self.eff, self.req | self.eff << 2, self.eps_mult, 0x7F, 0xFF, 0])
    else:
      body = bytes(7)
    out.append((0x6A5, body + bytes([b7]), self.bus.pt))
    return out

  def step(self, lat, desired):
    dat, ok = super().step(lat, desired)
    if drive(dat):
      b3 = dat[3]
      if 0xB0 <= b3 <= 0xB9:
        self.eps_mode = b3 & 0xF
      elif b3 == 0xC0:
        self.req = 0
      elif b3 in (0xC1, 0xC2, 0xC3):
        self.req = b3 & 3
    self.req_frames = self.req_frames + 1 if self.req else 0
    self.eff = self.req if self.req_frames >= 3 else 0
    return dat, ok


def collect(car, n, lat=True, desired=3.0):
  out = []
  for _ in range(n):
    dat, ok = car.step(lat, desired)
    assert ok, dat.hex()
    assert dat[3] in ALLOWED, hex(dat[3])
    car.wheel = desired if drive(dat) else car.wheel
    out.append(dat)
  return out


def test_only_the_t2f_accord_has_it_and_lever_0_sends_only_0x00():
  assert accord().CC.boost is not None and accord(angle=False).CC.boost is None
  car = BoostCar(accord(), lever=0, v=3.0, eps_mode=0)
  frames = []
  for i in range(400):
    car.set_speed(3.0 if i < 200 else 9.0)
    dat, ok = car.step(20 <= i < 380, 5.0)
    assert ok
    frames.append(dat)
  assert {f[3] for f in frames} == {0x00}


def test_boost_stream_checksum_counter_and_eps_req_eff():
  car = BoostCar(accord(), lever=1, v=3.0)
  frames = collect(car, 200)
  assert sum(f[3] == 0xC1 for f in frames) >= 200 - HOLD_FRAMES - 2 and car.req == 1 and car.eff == 1
  assert all(len(f) == 5 and honda_checksum_ok(f) for f in frames)
  assert all((f[4] & 0xF) == seeded_checksum(f) for f in frames)
  counters = [(f[4] >> 4) & 3 for f in frames]
  assert all(b == (a + 1) % 4 for a, b in zip(counters, counters[1:], strict=False))
  assert car.ci.CC.mode9.counts == {"req_mismatch": 0, "req_no_eff": 0, "mult3": 0}


def test_boost_off_when_disengaged_then_deferred_clear():
  car = BoostCar(accord(), lever=1, v=3.0)
  collect(car, 100, lat=False)
  collect(car, 200)
  assert car.req == 1
  frames = collect(car, 50, lat=False)
  assert all(f[3] == 0x00 for f in frames)                         # STANDBY: never a boost byte
  frames = collect(car, B.CLEAR_FRAMES + 1)
  assert all(drive(f) for f in frames)
  assert [f[3] for f in frames] == [0xC0] * B.CLEAR_FRAMES + [0x00] and car.req == 0   # the deferred clear on re-engage


def test_lever_off_file_sends_0xc0_not_0x00():
  car = BoostCar(accord(), lever=1, v=3.0)
  collect(car, HOLD_FRAMES + 20)
  car.configure(lever=0)
  frames = collect(car, 10)
  assert [f[3] for f in frames[:B.CLEAR_FRAMES + 1]] == [0xC0] * B.CLEAR_FRAMES + [0x00] and car.req == 0


def test_lever_b_files_never_put_0xc2_0xc3_on_the_bus():
  for lever in (2, 3):
    car = BoostCar(accord(), lever=lever, v=3.0)
    frames = collect(car, 300)
    assert any(f[3] == 0xC1 for f in frames) and not any(f[3] in (0xC2, 0xC3) for f in frames)


@pytest.mark.parametrize("what", ["pressed", "loop", "ref"])
def test_gates_on_the_car(what):
  car = BoostCar(accord(), lever=1, v=3.0)
  collect(car, HOLD_FRAMES + 20)
  assert car.ci.CC.boost.state == B.ON
  if what == "pressed":
    car.pressed = True
  elif what == "loop":
    car.loop = 0
  else:
    car.ref_latched = 0
  frames = collect(car, 30)
  assert not any(f[3] == 0xC1 for f in frames) and car.ci.CC.boost.state != B.ON
  if what != "ref":                                               # REF_LATCHED 0 also faults the sender (STANDBY)
    assert frames[0][3] == 0xC0 and car.req == 0


def test_angle_window_40_deg_on_the_car():
  car = BoostCar(accord(), lever=1, v=3.0)
  collect(car, HOLD_FRAMES + 20, desired=5.0)
  frames = collect(car, 30, desired=45.0)
  assert frames[0][3] == 0xC0 and car.ci.CC.boost.reason == B.ANGLE and car.req == 0


def test_mode9_mult3_stops_the_boost_at_once_and_for_the_drive(caplog):
  carlog.addHandler(caplog.handler)
  try:
    with caplog.at_level(logging.WARNING, logger=carlog.name):
      car = BoostCar(accord(), lever=1, v=3.0)
      collect(car, HOLD_FRAMES + 20)
      assert car.req == 1
      car.eps_mult = 3                                                # the EPS applies x2 without 0xC2 / 0xC3
      frames = collect(car, 400)
  finally:
    carlog.removeHandler(caplog.handler)
  assert frames[0][3] == 0xC0 and not any(f[3] == 0xC1 for f in frames) and car.req == 0
  assert car.ci.CC.boost.fault and car.ci.CC.boost.reason == B.FAULT_LATCHED
  text = "\n".join(r.getMessage() for r in caplog.records)
  assert "EPS mode9 ALERT MULT 3" in text and "EPS boost FAULT STOP" in text


def test_req_mismatch_alert_on_the_car(caplog):
  """The EPS stops hearing the 0xE4 frames: REQ stays 0 while we stream 0xC1."""
  carlog.addHandler(caplog.handler)
  try:
    with caplog.at_level(logging.WARNING, logger=carlog.name):
      car = BoostCar(accord(), lever=1, v=3.0)
      orig = car.step

      def deaf(lat, desired):
        dat, ok = orig(lat, desired)
        car.req = car.eff = 0
        return dat, ok
      car.step = deaf
      collect(car, HOLD_FRAMES + 50)
  finally:
    carlog.removeHandler(caplog.handler)
  text = "\n".join(r.getMessage() for r in caplog.records)
  assert "EPS mode9 ALERT req mismatch" in text and car.ci.CC.mode9.counts["req_mismatch"] == 1


def test_eps_reset_reselects_mode_9_inside_the_boost_stream():
  """Mode 9 pinned, boost on; the EPS loses the mode (tag 0): the next frame is 0xB9, the stream resumes the frame after.
  (A real reset also resets the 0x6A2 counter; this only drops the tag, so the boost keeps running.)"""
  car = BoostCar(accord(), lever=1, v=3.0, eps_mode=0, tele_mode=9)
  frames = collect(car, HOLD_FRAMES + 50)
  assert car.eps_mode == 9 and car.ci.CC.boost.state == B.ON
  car.eps_mode = 0
  frames = collect(car, 20)
  assert frames[0][3] == 0xB9 and all(f[3] == 0xC1 for f in frames[1:]) and car.eps_mode == 9


def test_carlog_lines(caplog):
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
  assert "EPS boost config: lever 1 (runs 1), max speed 8 m/s, max angle 40 deg" in text
  assert "EPS boost on: lever 1" in text and "byte 0xC1" in text
  assert "EPS boost off: reason speed" in text and "EPS boost cleared: 3 x 0xC0 sent" in text
