"""T2F Accord V15 fork side (meps/v15.py, 2026-12-14): EPS-silence detector, UDS/diag logger, stuck-wheel back-off, arm
drop, engage / cap / byte-3 logs, telemetry modes 10 / 11 (V15-CHOPSRC) with the build check, the clean restart after an
override, and the zero-speed flag (off by default). Units first, then the whole Accord path against libsafety (profile 9)."""
import logging
import math
from types import SimpleNamespace

from opendbc.car.carlog import carlog
from opendbc.car.honda.meps import telemetry as T
from opendbc.car.honda.meps import v15 as V
from opendbc.car.honda.modified_eps import ModifiedEpsSettings
from opendbc.car.honda.tests.test_accord9g_angle_mode import accord
from opendbc.car.honda.tests.test_eps_torque_mult import drive
from opendbc.car.honda.tests.test_eps_v14_nostall import V14Car, logs

DT = 0.01


class _Cap:
  def __init__(self, caplog):
    self.caplog = caplog

  def __enter__(self):
    carlog.addHandler(self.caplog.handler)
    self.caplog.set_level(logging.WARNING)
    return self

  def __exit__(self, *a):
    carlog.removeHandler(self.caplog.handler)


# --- telemetry 10 / 11 ---

def test_modes_10_11_parse_select_and_decode():
  assert T.parse_mode("10") == 10 and T.parse_mode("11\n") == 11
  assert T.parse_mode("12") is None and T.parse_mode("010") is None and T.parse_mode("-1") is None and T.parse_mode("8") == 8
  assert T.tele_byte3(10) == 0xBA and T.tele_byte3(11) == 0xBB and T.tele_byte3(12) == 0xB0
  b7 = 0x10 | (10 & 7) | 0x80
  assert T.tag_mode(b7) == 10
  d = T.decode_6a5_v12(bytes([0x12, 0x34, 0xFF, 0x00, 0x00, 0x10, 0x60, b7]))
  assert d["iq_ref"] == 0x1234 and d["iq_meas"] == -256 and d["lkas_cmd"] == 16 and d["p64"] == 1 and d["bridge"] == 1
  d = T.decode_6a5_v12(bytes([0x40, 0x00, 0x05, 0xFF, 0xFE, 0x00, 0x07, 0x10 | 3 | 0x80]))
  assert d["mode"] == 11 and d["p64"] == 1 and d["vq"] == 5 and d["rate_fb"] == -2 and d["base_assist"] == 7
  # the module's decoder agrees with the desktop's reference layout
  r = V.decode_mode10_11(bytes([0x12, 0x34, 0xFF, 0x00, 0x00, 0x10, 0x60, b7]))
  assert (r["iq_ref"], r["iq_meas"], r["lkas_cmd"], r["p64"], r["bridge"]) == (0x1234, -256, 16, 1, 1)


def test_build_is_v15():
  b7 = 0x10 | 2 | 0x80
  v14 = [bytes([0x6B, 0xAE, 0x5D, 0x33, 0x6D, 0xAE, 0xAE, b7])] * 60            # B1 == B5 == B6 every frame
  v15 = [bytes([0x10, i & 0xFF, 0x0F, 0x00, 0x01, 0x22, 0x20, b7]) for i in range(60)]
  assert V.build_is_v15(v14) is False and V.build_is_v15(v15) is True
  assert V.build_is_v15(v15[:49]) is None
  assert V.build_is_v15([bytes(7) + bytes([b7])] * 100) is None                # all-zero frames are uninformative


def test_force_reselect_after_silence():
  t = T.TeleSelect(8, T.SRC_FIXED)
  assert t.step(False, False, 0x10, True, True, standby=True) == 0xB8
  t.step(False, False, 0x90, True, True, standby=True)
  assert t.confirmed
  for _ in range(5):
    assert t.step(False, False, 0x90, True, True, standby=True) is None
  t.force_reselect("EPS back after a silence")
  assert t.step(False, False, 0x90, False, True, standby=True) == 0xB8          # next frame, no 100 ms gap
  assert t.step(False, False, 0x90, False, True, standby=True) is None


# --- silence watch ---

class FakeCP:
  def __init__(self):
    self.ts_nanos = {"EPS_LINEAR_ANGLE": {"COUNTER": 0}, "EPS_CAL_STATUS": {"COUNTER": 0}, "STEERING_SENSORS": {"STEER_ANGLE": 0}}
    self.t = 0

  def tick(self, eps=True, bus=True):
    self.t += 10_000_000
    if eps:
      self.ts_nanos["EPS_LINEAR_ANGLE"]["COUNTER"] = self.t
      self.ts_nanos["EPS_CAL_STATUS"]["COUNTER"] = self.t
    if bus:
      self.ts_nanos["STEERING_SENSORS"]["STEER_ANGLE"] = self.t


def test_silence_fires_after_1s_with_the_bus_up_and_logs_the_return(caplog):
  w, cp = V.EpsSilenceWatch(True), FakeCP()
  with _Cap(caplog):
    for _ in range(50):
      cp.tick()
      assert not w.update(cp, 29.0, 2.0, True, bytes(8))
    out = []
    for _ in range(150):
      cp.tick(eps=False)
      out.append(w.update(cp, 29.0, 2.0, True, bytes([1, 2, 3, 4, 5, 6, 7, 0x90])))
    assert not any(out[:99]) and all(out[100:])
    cp.tick()
    assert not w.update(cp, 28.0, 1.0, False, None)
  text = logs(caplog)
  assert "EPS silent #1: no 0x6A2 / 0x6A4 for 1.00 s" in text and "v_ego 29.0" in text and "mode 8" in text, text
  assert "EPS frames back after 1.5 s silent (#1)" in text
  assert w.returns == 1 and w.events == 1


def test_silence_ignores_a_dead_bus_and_never_fires_before_the_first_frame():
  w, cp = V.EpsSilenceWatch(True), FakeCP()
  for _ in range(300):
    cp.tick(eps=False)
    assert not w.update(cp, 0.0, 0.0, False, None)          # never seen
  for _ in range(10):
    cp.tick()
    w.update(cp, 0.0, 0.0, False, None)
  for _ in range(300):
    cp.tick(eps=False, bus=False)                           # ignition off: the whole bus stops
    assert not w.update(cp, 0.0, 0.0, False, None)
  assert not V.EpsSilenceWatch(False).update(cp, 0, 0, False, None)


# --- diag watch ---

def test_diag_watch_external_vs_this_device(caplog):
  w = V.DiagWatch(True)
  t = 1_000_000_000
  with _Cap(caplog):
    # route 76: functional tester present, then 0x22 F181 per ECU, received on bus 0 and forwarded to bus 2 (src 130)
    w.scan([(t, [(0x18DBEFF1, bytes.fromhex("023e00"), 0), (0x18DBEFF1, bytes.fromhex("023e00"), 130)])])
    for i, ecu in enumerate((0x05, 0x08, 0x30, 0x60)):
      tt = t + (i + 1) * 500_000_000
      req = bytes.fromhex("0322f18100000000")
      w.scan([(tt, [(0x18DA00F1 | ecu << 8, req, 0), (0x18DA00F1 | ecu << 8, req, 130)])])
    w.scan([(t + 10_000_000_000, [(0x1A6, bytes(8), 0)])])   # 7 s later: the burst closes
    # this device transmitting (tx echo, no matching rx)
    w.scan([(t + 20_000_000_000, [(0x18DA30F1, bytes.fromhex("0322f181"), 129)])])
  text = logs(caplog)
  assert "UDS/diag traffic #1 from an external tester on the car bus (not sent by this device)" in text, text
  assert "#1 ended: 5 frames, 5 requests to 5 ECUs" in text and "from external" in text
  assert "UDS/diag traffic #2 from this device" in text


def test_diag_watch_ignores_normal_traffic():
  w = V.DiagWatch(True)
  w.scan([(1, [(0x1A6, bytes(8), 0), (0x6A2, bytes(8), 0), (0xE4, bytes(5), 128)])])
  assert w.bursts == 0


# --- stuck back-off ---

def test_stuck_backoff_walks_outward_effort_to_zero_then_hands_back():
  s = V.StuckBackoff()
  outs = []
  for _ in range(int(3.0 / DT)):
    s.tick()
    outs.append(s.step(130.0, 120.0, 0.0, 4.0))            # wants +10 deg outward, wheel stuck at 120
    if s.handback:
      break
  assert outs[0] == 130.0 and outs[25] == 130.0              # nothing before 0.3 s
  assert abs(outs[29 + 25] - 125.0) < 0.5                    # half way down the 0.5 s walk
  assert min(outs) == 120.0                                  # down to 0 effort
  assert s.handback and s.handbacks == 1
  assert any("hand-back #1" in m for m in s.logs)
  n = 0
  while s.handback:
    s.tick()
    n += 1
  assert n == round(V.HANDBACK_HOLD_S / DT)


def test_stuck_backoff_never_limits_unwinding_and_outside_the_region():
  s = V.StuckBackoff()
  for _ in range(200):
    assert s.step(100.0, 120.0, 0.0, 4.0) == 100.0          # inward (unwinding) effort
  s = V.StuckBackoff()
  for _ in range(200):
    assert s.step(80.0, 70.0, 0.0, 4.0) == 80.0             # |wheel| <= 80
  s = V.StuckBackoff()
  for _ in range(200):
    assert s.step(130.0, 120.0, 0.0, 9.0) == 130.0          # v >= 8 m/s
  s = V.StuckBackoff()
  for _ in range(200):
    assert s.step(130.0, 120.0, 20.0, 4.0) == 130.0         # the wheel is moving toward the target
  s = V.StuckBackoff()
  for _ in range(200):
    assert s.step(-130.0, -120.0, 0.0, 4.0) <= -120.0       # mirrored: only shrinks, sign kept


def test_stuck_backoff_releases_when_the_wheel_moves():
  s = V.StuckBackoff()
  for _ in range(50):
    s.step(130.0, 120.0, 0.0, 4.0)
  assert s.active and s.limited
  out = [s.step(130.0, 120.0, 15.0, 4.0) for _ in range(300)]
  assert not s.active and out[-1] == 130.0
  assert all(b >= a - 1e-9 for a, b in zip(out, out[1:], strict=False))


# --- arm drop ---

def test_arm_drop_needs_3_arm_frames_in_100ms_while_steering_below_12ms():
  a = V.ArmDrop()
  arm = lambda t: (t, bytes(7) + bytes([0x18]))
  calm = lambda t: (t, bytes(7) + bytes([0x10]))
  assert not a.step([arm(0), calm(4_000_000), arm(8_000_000)], True, True, 4.0, 100.0)
  assert not a.step([arm(200_000_000)], True, True, 4.0, 100.0)       # the first two are outside the window
  assert not a.step([arm(210_000_000)], True, True, 4.0, 100.0)
  assert a.step([arm(220_000_000)], True, True, 4.0, 100.0) and a.drops == 1
  frames = 1
  while a.step([], True, True, 4.0, 100.0):
    frames += 1
  assert frames == round(V.ARM_DROP_S / DT)
  b = V.ArmDrop()
  assert not b.step([arm(i * 4_000_000) for i in range(5)], True, True, 20.0, 5.0)   # highway: no drop
  c = V.ArmDrop()
  assert not c.step([arm(i * 4_000_000) for i in range(5)], True, False, 4.0, 100.0)  # not steering
  d = V.ArmDrop()
  assert not d.step([arm(i * 4_000_000) for i in range(5)], False, True, 4.0, 100.0)  # no valid tag


# --- the car path ---

class V15Car(V14Car):
  """V14Car whose EPS also takes 0xBA / 0xBB, can go silent (no 0x6A2 / 0x6A4 / 0x6A5), and can set the arm bit."""
  def __init__(self, ci, arm=False, **kw):
    self.silent = False
    self.arm = arm
    self.flags = {}
    super().__init__(ci, **kw)

  def set(self, code, scale, dwell=True, min_speed=0.0):
    lever, ms, ma = getattr(self, "lever", 0), getattr(self, "max_speed", 8.0), getattr(self, "max_angle", 40.0)
    tm = getattr(self, "tele_mode", None)
    flags = getattr(self, "flags", {})
    self.ci.CC.modified_eps_settings = SimpleNamespace(current=lambda: ModifiedEpsSettings(
      dwell_limit=dwell, torque_mult_code=code, mult_lat_scale=scale, mult_min_speed=min_speed, boost_lever=lever,
      boost_max_speed=ms, boost_max_angle=ma, tele_mode=tm or 0, tele_source="fixed" if tm is not None else "default",
      **flags))

  def frames(self):
    out = super().frames()
    # the rest of the car bus (0x156): the silence watch only fires while it keeps coming
    out.append(self.packer.make_can_msg("STEERING_SENSORS", self.bus.pt, {"STEER_ANGLE": self.wheel, "COUNTER": self.k % 4}))
    if self.silent:
      return [f for f in out if f[0] not in (0x6A2, 0x6A4, 0x6A5)]
    if self.arm:
      out = [(a, d[:7] + bytes([d[7] | 0x08]), b) if a == 0x6A5 else (a, d, b) for a, d, b in out]
    return out

  def step(self, lat, desired):
    dat, ok = super().step(lat, desired)
    if 0xBA <= dat[3] <= 0xBB:
      self.eps_mode = dat[3] & 0xF
    return dat, ok


ALLOWED_DRIVE = {0x00, 0xC0, 0xC1} | {0xB0 | m for m in range(12)}
ALLOWED_STANDBY = {0x00} | {0xB0 | m for m in range(12)}


def run(car, n, lat=False, desired=0.0):
  out = []
  for _ in range(n):
    dat, ok = car.step(lat, desired)
    assert ok, dat.hex()
    assert dat[3] in (ALLOWED_DRIVE if drive(dat) else ALLOWED_STANDBY), dat.hex()
    car.wheel = desired if drive(dat) else car.wheel
    out.append(dat)
  return out


def test_mode_10_selected_with_0xBA_and_panda_takes_it(caplog):
  car = V15Car(accord(), lever=0, v=3.0, eps_mode=0, tele_mode=10)
  with _Cap(caplog):
    frames = run(car, 60, lat=True, desired=2.0)
  assert any(f[3] == 0xBA for f in frames) and car.eps_mode == 10
  assert "EPS 0xE4 byte 3 0xba first sent" in logs(caplog)


def test_eps_silence_drops_lateral_logs_and_reselects_on_return(caplog):
  car = V15Car(accord(), lever=0, v=6.0, eps_mode=0, tele_mode=8)
  run(car, 80, lat=True, desired=2.0)
  assert car.eps_mode == 8
  with _Cap(caplog):
    car.silent = True
    quiet = run(car, 150, lat=True, desired=2.0)
    assert car.ci.CS.eps_silence.silent
    car.silent = False
    car.eps_mode = 0                       # the EPS rebooted while silent
    back = run(car, 40, lat=True, desired=2.0)
  assert not any(drive(f) for f in quiet[110:])
  assert any(f[3] == 0xB8 for f in back) and car.eps_mode == 8
  text = logs(caplog)
  assert "EPS silent #1" in text and "EPS frames back after" in text, text
  assert "EPS tele: EPS back after a silence: re-selecting mode 8" in text or "EPS tele tag: mode 0" in text
  assert "EPS disengage #" in text


def test_arm_chatter_drops_the_request_for_1s_and_faults(caplog):
  car = V15Car(accord(), lever=0, v=4.0, eps_mode=8, tele_mode=8, wheel=0.0)
  run(car, 200, lat=True, desired=2.0)
  with _Cap(caplog):
    car.arm = True
    frames = run(car, 30, lat=True, desired=2.0)
    car.arm = False
    later = run(car, 200, lat=True, desired=2.0)
  assert not all(drive(f) for f in frames)
  assert car.ci.CC.arm_drop.drops >= 1
  assert any(drive(f) for f in later[110:])
  text = logs(caplog)
  assert "EPS arm drop #1" in text and "EPS arm drop over" in text and "EPS engage #" in text


def test_arm_drop_flag_off_keeps_steering():
  car = V15Car(accord(), lever=0, v=4.0, eps_mode=8, tele_mode=8)
  car.flags = dict(arm_drop=False, stall_guard=False)
  car.configure()
  run(car, 200, lat=True, desired=2.0)
  car.arm = True
  frames = run(car, 100, lat=True, desired=2.0)
  assert all(drive(f) for f in frames) and car.ci.CC.arm_drop.drops == 0


def test_override_release_restarts_from_the_wheel(caplog):
  car = V15Car(accord(), lever=0, v=4.0, eps_mode=8, tele_mode=8)
  run(car, 150, lat=True, desired=20.0)
  car.pressed = True
  for _ in range(50):
    dat, ok = car.step(True, 20.0)
    assert ok
    car.wheel = 0.0 if car.wheel > 0 else car.wheel        # the driver holds the wheel at 0
  with _Cap(caplog):
    car.pressed = False
    rel = run(car, 30, lat=True, desired=20.0)
  assert not drive(rel[0]) and drive(rel[1])
  assert "EPS override release" in logs(caplog)


def test_zero_speed_flag_off_by_default_and_on_lifts_the_min_speed_gate():
  assert ModifiedEpsSettings().zero_speed is False and ModifiedEpsSettings().min_steer_speed_mph == 1
  car = V15Car(accord(), lever=0, v=0.2, eps_mode=8, tele_mode=8)
  car.flags = dict(min_steer_speed_mph=1)
  car.configure()
  assert not any(drive(f) for f in run(car, 100, lat=True, desired=0.0))
  car.flags = dict(min_steer_speed_mph=1, zero_speed=True)
  car.configure()
  assert any(drive(f) for f in run(car, 100, lat=True, desired=0.0))


def test_v15_parts_only_on_the_t2f_accord():
  assert accord().CC.stuck is not None and accord(angle=False).CC.stuck is None
  assert accord().CS.eps_silence.enabled and not accord(angle=False).CS.eps_silence.enabled
  assert accord().CS.diag_watch.enabled and not accord(angle=False).CS.diag_watch.enabled


def test_effort_cap_log(caplog):
  car = V15Car(accord(), lever=0, v=4.0, eps_mode=8, tele_mode=8)
  car.flags = dict(arm_drop=False)
  car.configure()
  run(car, 200, lat=True, desired=2.0)
  with _Cap(caplog):
    car.arm = True
    for _ in range(60):
      dat, ok = car.step(True, 40.0)
      assert ok
      # the wheel lags far behind (a stall): the guard caps the effort
  assert "EPS effort cap on #1" in logs(caplog)
  assert math.isfinite(car.ci.CC.angle_sender.guard_ceiling)
