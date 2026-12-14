"""V14-NOSTALL fork handoff 2026-12-14 (workspace specs/2026-12-14-v14-nostall-fork-handoff.md), items 1 and 3:

  1. Mode-8 telemetry for the whole drive: the 0xB8 select may ride on a STANDBY frame (panda profile 9 allows 0xB0-0xB9
     there, lateral or not), so it goes out at drive start and on the first frame after an EPS reset (0x6A2 reset or the tag
     leaving the mode), engaged or not. Mode 8 B6 is logged at drive start (baseline) and on the first mode-8 frame after
     each reset; 0x6A5 B7 arm / engage counts are logged.
  3. The DRIVE frames panda blocked during a hard override (STEER_STATUS 2: panda's stock-AOL policy withdraws lateral on that
     0x190 frame, openpilot's latActive follows 1-3 frames later) go out as STANDBY on the same frame instead.

Unit tests for TeleSelect / schedule_byte3, then the whole Accord path (CarInterface, CarController, packer) against panda's
own safety code (libsafety, profile 9) with a V13/V14 EPS model that takes the select on any frame."""
import logging

from opendbc.car.carlog import carlog
from opendbc.car.honda.meps import boost as B
from opendbc.car.honda.meps import telemetry as T
from opendbc.car.honda.tests.test_accord9g_angle_mode import accord
from opendbc.car.honda.tests.test_eps_torque_mult import drive
from opendbc.car.honda.tests.test_eps_v13_boost import BoostCar

TAG0 = 0x10                 # mode 0, engaged
TAG8 = 0x10 | 0x80          # mode 8 (bit 7 = mode bit 3), engaged
STANDBY_OK = {0x00} | {0xB0 | m for m in range(10)}


# --- TeleSelect / scheduler units ---

def test_select_rides_on_standby_at_drive_start():
  """Before this change the first select waited for a ready DRIVE frame (route 72: 33.7 s in). Now the first STANDBY frame
  with the tag showing mode 0 selects."""
  t = T.TeleSelect(8, T.SRC_FIXED)
  assert t.step(False, False, TAG0, True, True, standby=True) == 0xB8
  # the old rule: no STANDBY frame, a DRIVE frame that is not ready yet -> nothing
  t = T.TeleSelect(8, T.SRC_FIXED)
  assert t.step(True, False, TAG0, True, True, standby=False) is None


def test_reset_count_reselects_on_the_next_frame_without_the_gap():
  t = T.TeleSelect(8, T.SRC_FIXED)
  assert t.step(False, False, TAG0, True, True, standby=True, reset_count=0) == 0xB8
  assert t.step(False, False, TAG8, True, True, standby=True, reset_count=0) is None     # confirmed
  assert t.confirmed
  for _ in range(3):
    assert t.step(False, False, TAG8, True, True, standby=True, reset_count=0) is None
  # an EPS reset (0x6A2 gap, counter 1) while the tag is stale (the EPS is rebooting): select at once, then every 100 ms
  assert t.step(False, False, TAG8, False, True, standby=True, reset_count=1) == 0xB8
  out = [t.step(False, False, TAG8, False, True, standby=True, reset_count=1) for _ in range(25)]
  assert [i for i, b in enumerate(out) if b is not None] == [9, 19]
  # an old mode-8 tag does not confirm: only one after a select that went out after the reset
  assert not t.confirmed
  assert t.step(False, False, TAG8, True, True, standby=True, reset_count=1) is None and t.confirmed
  assert t.resets == 1


def test_reset_on_a_drive_frame_still_needs_ready():
  """A DRIVE frame before the SSV3 latch is ready may not carry a select (the board latches on DRIVE + 0x00)."""
  t = T.TeleSelect(8, T.SRC_FIXED)
  t.step(False, False, TAG8, True, True, standby=True, reset_count=0)
  assert t.step(True, False, TAG0, True, True, standby=False, reset_count=1) is None
  assert t.step(True, True, TAG0, True, True, standby=False, reset_count=1) == 0xB8


def test_tag_drop_reselects_on_standby():
  t = T.TeleSelect(8, T.SRC_FIXED)
  assert t.step(False, False, TAG0, True, True, standby=True) == 0xB8
  for _ in range(20):
    t.step(False, False, TAG8, True, True, standby=True)
  assert t.confirmed
  assert t.step(False, False, TAG0, True, True, standby=True) == 0xB8     # the first mode-0 frame, no 100 ms wait


def test_mode_0_drive_never_selects():
  t = T.TeleSelect(0, T.SRC_DEFAULT)
  assert all(t.step(False, False, TAG0, True, True, standby=True, reset_count=i // 50) is None for i in range(300))


def test_schedule_standby_carries_only_a_select():
  assert B.schedule_byte3(False, 0xB8, None, standby=True) == 0xB8
  assert B.schedule_byte3(False, None, 0xC1, standby=True) == 0x00
  assert B.schedule_byte3(False, 0xB8, 0xC1, standby=True) == 0xB8
  assert B.schedule_byte3(False, 0xC1, None, standby=True) == 0x00      # never anything but 0xB0-0xB9 there
  assert B.schedule_byte3(False, 0xB8, None, standby=False) == 0x00     # a not-ready DRIVE frame: 0x00 as before
  assert B.schedule_byte3(True, 0xB8, 0xC1) == 0xB8 and B.schedule_byte3(True, None, 0xC1) == 0xC1


# --- the car path ---

class V14Car(BoostCar):
  """BoostCar with an EPS that takes 0xB0-0xB9 on any frame (its 0xE4 hook runs on every frame that passes DLC, counter
  and checksum), answers mode 8 with B6 = brownout, can reset (0x6A2 gap > 60 ms, counter resumes at 1, mode back to 0),
  and a STEER_STATUS (0x190) value."""
  def __init__(self, ci, brownout=0, status=0, **kw):
    self.brownout = brownout
    self.status = status
    self.skip_ms = 0
    super().__init__(ci, **kw)

  def frames(self):
    out = [f for f in super().frames() if f[0] != 0x6A5]
    m = self.eps_mode
    b7 = 0x10 | (m & 7) | ((m >> 3) & 1) << 7
    body = bytes([0, 0, 0, self.k & 0xFF, 0x70, 0x31, self.brownout]) if m == 8 else bytes(7)
    out.append((0x6A5, body + bytes([b7]), self.bus.pt))
    out.append(self.packer.make_can_msg("STEER_STATUS", self.bus.pt, {"STEER_STATUS": self.status, "COUNTER": self.k % 4}))
    return out

  def step(self, lat, desired):
    dat, ok = super().step(lat, desired)
    if 0xB0 <= dat[3] <= 0xB9:
      self.eps_mode = dat[3] & 0xF
    return dat, ok

  def reset(self):
    """An EPS reboot: ~110 ms without 0x6A2 / 0x6A5, then the counter resumes at 1 and the mode is 0."""
    self.t += 100_000_000
    while (self.k + 1) % 4 != 1:
      self.k += 1
    self.eps_mode = 0


def run(car, n, lat=False, desired=0.0):
  out = []
  for _ in range(n):
    dat, ok = car.step(lat, desired)
    assert ok, dat.hex()
    assert dat[3] in (B_ALLOWED if drive(dat) else STANDBY_OK), dat.hex()
    car.wheel = desired if drive(dat) else car.wheel
    out.append(dat)
  return out


B_ALLOWED = {0x00, 0xC0, 0xC1} | {0xB0 | m for m in range(10)}


def logs(caplog):
  return "\n".join(r.getMessage() for r in caplog.records)


def test_mode8_selected_on_the_first_standby_frame_and_panda_takes_it(caplog):
  car = V14Car(accord(), lever=0, v=0.0, eps_mode=0, tele_mode=8, ssv3_ready=False)
  carlog.addHandler(caplog.handler)
  caplog.set_level(logging.WARNING)
  try:
    frames = run(car, 30, lat=False)
  finally:
    carlog.removeHandler(caplog.handler)
  first = next(i for i, f in enumerate(frames) if f[3] == 0xB8)
  assert first <= 1 and not drive(frames[first]) and car.eps_mode == 8
  assert sum(f[3] == 0xB8 for f in frames) == 1                       # confirmed: no more selects
  text = logs(caplog)
  assert "EPS mode8 baseline: B6 brownout 0 (expected 0)" in text and "on STANDBY" in text


def test_reset_while_not_engaged_reselects_and_logs_b6(caplog):
  car = V14Car(accord(), lever=0, v=3.0, eps_mode=0, tele_mode=8, ssv3_ready=False)
  run(car, 50, lat=False)
  assert car.eps_mode == 8
  carlog.addHandler(caplog.handler)
  caplog.set_level(logging.WARNING)
  try:
    car.brownout = 2
    car.reset()
    frames = run(car, 30, lat=False)
  finally:
    carlog.removeHandler(caplog.handler)
  assert frames[0][3] == 0xB8 and not drive(frames[0]) and car.eps_mode == 8
  text = logs(caplog)
  assert "EPS mode8 after reset #1: B6 brownout 2 (baseline 0): B6 rose: undervoltage (R3) trip" in text, text
  assert "EPS reset #1" in text


def test_reset_while_engaged_hard_reset_signature(caplog):
  car = V14Car(accord(), lever=0, v=3.0, eps_mode=0, tele_mode=8)
  run(car, 50, lat=True, desired=2.0)
  assert car.eps_mode == 8
  carlog.addHandler(caplog.handler)
  caplog.set_level(logging.WARNING)
  try:
    car.reset()
    frames = run(car, 40, lat=True, desired=2.0)
  finally:
    carlog.removeHandler(caplog.handler)
  sel = [i for i, f in enumerate(frames) if f[3] == 0xB8]
  assert sel and sel[0] <= 1 and car.eps_mode == 8
  assert "B6 unchanged: hard reset (watchdog or reset pin)" in logs(caplog)


def test_boost_bytes_never_on_standby():
  """Boost file on: 0xC1 / 0xC0 only on DRIVE frames; STANDBY carries 0x00 or the select."""
  car = V14Car(accord(), lever=1, v=3.0, eps_mode=0, tele_mode=8)
  frames = run(car, 120, lat=True, desired=2.0) + run(car, 60, lat=False)
  assert any(f[3] == 0xC1 for f in frames)
  assert all(f[3] in STANDBY_OK for f in frames if not drive(f))


def test_status_2_goes_standby_on_the_same_frame(caplog):
  """STEER_STATUS 2 (hard override): STANDBY on that very frame (panda withdraws lateral on it), DRIVE again once it clears;
  latActive stays True throughout (openpilot's own drop comes 1-3 frames later)."""
  car = V14Car(accord(), lever=0, v=6.0, eps_mode=8, tele_mode=8)
  run(car, 60, lat=True, desired=2.0)
  carlog.addHandler(caplog.handler)
  caplog.set_level(logging.WARNING)
  try:
    car.status = 2
    hit = run(car, 3, lat=True, desired=2.0)
    car.status = 0
    back = run(car, 10, lat=True, desired=2.0)
  finally:
    carlog.removeHandler(caplog.handler)
  assert not any(drive(f) for f in hit)
  assert any(drive(f) for f in back)
  assert "EPS status 2: STANDBY this frame" in logs(caplog)
  for st in (3, 4):
    car.status = st
    assert all(drive(f) for f in run(car, 5, lat=True, desired=2.0)), st


def test_b7_summary_line(caplog):
  car = V14Car(accord(), lever=0, v=3.0, eps_mode=0, tele_mode=8)
  carlog.addHandler(caplog.handler)
  caplog.set_level(logging.WARNING)
  try:
    run(car, 3100, lat=True, desired=2.0)
  finally:
    carlog.removeHandler(caplog.handler)
  line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("EPS B7:"))
  assert "armed while engaged 0 (0.0%)" in line
