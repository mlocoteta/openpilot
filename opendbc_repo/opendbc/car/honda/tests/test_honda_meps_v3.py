"""Protocol v3 on the openpilot side (meps/protocol.py; spec rwd-xray lab/PROTOCOL_V3_20261125.md): a build in V3_BUILDS
(0x15 only) gets angle frames marked in byte 2 (bits 3:2 = 3, request bit 0, bit 6 = DRIVE 0x4C), byte 3 0, and STANDBY
(0x0D, target 0) while not steering. Build 0x15 owns the override law, so openpilot never sends YIELD. Every other build
(v2 0x0B-0x0D, prototypes 0x0E-0x14, newer) faults "unknown_build" and gets only STANDBY frames, which they ignore (request 0)."""
import dataclasses

import pytest

from opendbc.car.honda.meps import protocol as P
from opendbc.car.honda.modified_eps import DEFAULT_SETTINGS
from opendbc.car.honda.tests import test_honda_meps_angle_mode as T
from opendbc.car.honda.tests.test_eps_cal_status import Feed, v4


@pytest.fixture(autouse=True)
def angle_on():
  T.ANGLE[0] = True
  yield
  T.ANGLE[0] = False


def start(status=None, **settings):
  ci = T.clarity()
  if settings:
    ci.CC.modified_eps_settings = type("S", (), {"current": lambda self: dataclasses.replace(DEFAULT_SETTINGS, **settings)})()
  f = Feed(ci)
  f.run(status or [v4(counter=k % 4) for k in range(8)])
  return ci, f


def start_v3(**kw):
  from opendbc.car.honda.tests.test_linear_angle import lin_frame
  ci, f = start([v4(build=0x15, steering=True, counter=k % 4) for k in range(8)], **kw)
  for k in range(4):
    ci.update([(f.t + (k + 1) * 10_000_000, [(0x6A2, lin_frame(0.0, 0.0, k), 0)])])
  assert ci.CS.linear_angle.steer_ok and ci.CS.eps_cal_status.protocol == 3
  return ci, f


def target(fr):
  return int.from_bytes(fr[0:2], "big", signed=True)


def test_codec():
  assert P.V3_DRIVE == 0x4C and P.V3_STANDBY == 0x0D
  assert P.is_v3_angle(0x4C)
  assert not any(P.is_v3_angle(b) for b in (0x0C, 0x0D, 0x4D, 0x8C, 0xCC, 0x1C, 0x2C, 0x0E, 0x08, 0x48, 0xC8, 0x00))   # YIELD 0x0C is not a frame
  assert P.protocol_of(0x15) == 3 and all(P.protocol_of(b) is None for b in (0x0B, 0x0C, 0x0D, 0x0E, 0x0F, 0x14, 0x16, 0x20, -1))
  assert P.KNOWN_BUILDS == P.V3_BUILDS == {0x15} == P.LINEAR_ANGLE_BUILDS   # explicit: a newer build ID stays unsupported
  assert not any(hasattr(P, n) for n in ("byte3_v2", "V2_BUILDS", "v3_byte2", "V3_ANGLE", "never_yields", "yield_tracks_wheel"))


def test_v3_idle_is_standby():
  ci, _ = start_v3()
  _, idle = T.e4(ci, False, 0.0, 0.0, v=20.0)
  assert idle[0:2] == bytes(2) and idle[2] == P.V3_STANDBY and idle[3] == 0


def test_v3_engage_drive_frames():
  ci, _ = start_v3()
  eng = [T.e4(ci, True, 5.0, 0.0, v=20.0)[1] for _ in range(200)]
  assert all(f[2] == 0x4C and f[3] == 0 for f in eng)                    # DRIVE marker, request 0, byte 3 0, every frame
  tg = [target(f) for f in eng]
  assert abs(tg[0]) <= 2 and tg[-1] == -50                             # from the wheel to the plan (raw = -10 x deg)


def _e4_rate(ci, lat, angle_des, measured, rate, v, pressed=False, t=[5_000_000_000]):
  from opendbc.car import structs
  ci.CS.out = structs.CarState(vEgo=float(v), steeringAngleDeg=float(measured), steeringRateDeg=float(rate),
                               steeringPressed=bool(pressed)).as_reader()
  cc = structs.CarControl(latActive=lat)
  cc.actuators.steeringAngleDeg = float(angle_des)
  t[0] += 10_000_000
  _, frames = ci.apply(cc.as_reader(), t[0])
  return next(bytes(x[1]) for x in frames if x[0] == 0xE4)


def test_v3_press_never_yields_and_the_target_stays_the_plan():
  # build 0x15 owns the override law: a press (and the hold after it) never turns into YIELD frames, every frame stays DRIVE
  # and the target is the plan, wherever the driver turns the wheel
  ci, _ = start_v3()
  for _ in range(200):
    T.e4(ci, True, 5.0, 0.0, v=20.0)
  press = [T.e4(ci, True, 5.0, -8.0, v=20.0, pressed=True)[1] for _ in range(80)]
  assert all(f[2] == 0x4C and f[3] == 0 for f in press)
  assert all(target(f) == -50 for f in press)                            # the plan (5 deg), not the wheel
  rel = [T.e4(ci, True, 5.0, -8.0, v=20.0)[1] for _ in range(80)]
  assert all(f[2] == 0x4C and target(f) == -50 for f in rel)


def test_v3_fast_press_and_release_never_yield():
  ci, _ = start_v3()
  for _ in range(100):
    _e4_rate(ci, True, 0.0, 0.0, 0.0, 8.0)
  frames = [_e4_rate(ci, True, 0.0, 40.0, 200.0, 8.0, pressed=True) for _ in range(30)]
  frames += [_e4_rate(ci, True, 0.0, 40.0, 200.0, 8.0) for _ in range(10)]
  assert all(f[2] == 0x4C for f in frames)
  assert not hasattr(ci.CS, "press_start_scale") and not hasattr(ci.CC, "release_hold") and not hasattr(ci.CC, "angle_yield")


def test_v3_wheel_beyond_the_limit_never_yields():
  # a press that takes the wheel past panda's 3.6 m/s^2 angle: the frames stay DRIVE at the limit (no STANDBY, no YIELD)
  from opendbc.car.honda import honda_meps_angle_mode as cam
  ci, _ = start_v3()
  lim = cam.std_angle_limit(20.0, True)
  for _ in range(100):
    T.e4(ci, True, 5.0, 0.0, v=20.0)
  over = [T.e4(ci, True, 5.0, lim + 20.0, v=20.0, pressed=True)[1] for _ in range(50)]
  assert all(f[2] == 0x4C and abs(target(f)) <= round(10 * lim) + 1 for f in over)


def test_v3_frames_never_carry_the_request_or_byte3():
  ci, _ = start_v3()
  frames = [T.e4(ci, False, 0.0, 0.0)[1]] + [T.e4(ci, True, 5.0, 0.0)[1] for _ in range(50)] + \
           [T.e4(ci, True, 5.0, -3.0, pressed=True)[1] for _ in range(20)]
  for f in frames:
    assert not f[2] & 0x80 and f[3] == 0 and f[2] & 0x0C == 0x0C
    assert f[2] == 0x4C or (f[2] == P.V3_STANDBY and f[0:2] == bytes(2))   # DRIVE or STANDBY, never 0x0C YIELD


@pytest.mark.parametrize("build", (0x0B, 0x0C, 0x0D, 0x0E, 0x0F, 0x10, 0x11, 0x12, 0x13, 0x14, 0x16))
def test_other_builds_get_only_standby(build):
  # v2 builds, the prototypes below 0x15 and a build newer than this openpilot: unknown_build, only STANDBY frames (any other
  # EPS firmware ignores them)
  ci, _ = start([v4(build=build, steering=True, counter=k % 4) for k in range(8)])
  assert ci.CS.eps_cal_status.fault == "unknown_build" and ci.CS.eps_cal_status.protocol is None
  for lat in (False, True, True):
    _, fr = T.e4(ci, lat, 5.0, 0.0)
    assert fr[0:2] == bytes(2) and fr[2] == P.V3_STANDBY and fr[3] == 0


@pytest.mark.parametrize("dbc", ("acura_rdx_2020_can_generated", "honda_civic_hatchback_ex_2017_can_generated",
                                 "honda_clarity_hybrid_2018_can_generated"))
def test_v3_packer_byte2_on_bosch_and_nidec(dbc):
  from opendbc.can import CANPacker
  from opendbc.car.honda import hondacan
  can = type("C", (), {"lkas": 0})()
  pk = CANPacker(dbc)
  for b2, tg in ((0x4C, -1234), (0x0D, 0)):
    _, dat, _ = hondacan.create_steering_control(pk, can, tg, True, False, v3_byte2=b2)
    assert dat[2] == b2 and dat[3] == 0 and int.from_bytes(dat[0:2], "big", signed=True) == tg
