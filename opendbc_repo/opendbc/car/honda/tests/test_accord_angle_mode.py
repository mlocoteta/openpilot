"""Accord 10G (TVA, V850E2) angle mode on the TVA angle build 0x15 (39990+TVA+A160: the stock A160 app plus the fleet 0x15 angle
loop, rwd-xray lab/RELEASE_TVA_0x15_20261204): panda row 8 (the Accord's own model,
16.40 / 2.83 / -0.0008, the EPS's clamp model; profile bit 3 = safety param bit 8, Bosch-only), Bosch, and the angle-only PTM image (mode 0 is the
stock A160 torque firmware).

Real Accord CarParams: CarInterface.get_params on the CAN fingerprint and carFw a 2018-22 Accord fingerprinted with
(accord_tva_fingerprint.json, a public V300 drive), with its EPS image swapped. On the Accord every EPS frame is on comma bus 1
(the Bosch powertrain bus, CanBus.pt), so 0x6A2 / 0x6A4 arrive there and panda's 0x6A2 RX check is on bus 1.

The ',' angle-loop firmware (39990-TVA,A16x / A34x, test_accord_angle_loop.py) is a different EPS law with its own path: these
tests also check that the two never mix. Same harness as the RDX (test_rdx_angle_mode.Car): the real CarInterface / CarController /
packer, every 0xE4 through panda's own safety code (libsafety, hondaBosch with the angle bit and profile 8)."""
import json
from pathlib import Path

import pytest

from opendbc.car import structs
from opendbc.car.fw_versions import match_fw_to_car
from opendbc.car.honda import honda_meps_angle_mode as cam
from opendbc.car.honda import stock_aol
from opendbc.car.honda.angle_profiles import ANGLE_PROFILES, OWN_GEOMETRY, own_angle_limit, safety_param_bits, vm_angle_limit
from opendbc.car.honda.hondacan import CanBus
from opendbc.car.honda.interface import CarInterface
from opendbc.car.honda.meps.linear_angle import SEND_FRAMES, STALE_FRAMES
from opendbc.car.honda.steer_ratio import ACCORD_ANGLE_LOOP_STEER_RATIO
from opendbc.car.honda.tests.test_rdx_angle_mode import DRIVE, SAFETY, Car, request
from opendbc.car.honda.values import CAR, HondaFlags, HondaSafetyFlags, MODIFIED_EPS_FW, is_accord_eps_angle_loop_fw, is_angle_image
from opendbc.safety.tests.libsafety import libsafety_py

ANGLE_FW = b'39990+TVA+A160\x00\x00'      # angle PTM (build 0x15 on the stock A160 app)
STOCK_FW = b'39990-TVA-A160\x00\x00'
ANGLE_LOOP_FW = b'39990-TVA,A16C\x00\x00'  # V300 angle-loop firmware (its own path)
PROFILE_BITS = 0xE100   # bits 15:13 + bit 8 (profile bit 3)
PROFILE = ANGLE_PROFILES[CAR.HONDA_ACCORD]
FIXTURE = json.loads((Path(__file__).parent / "accord_tva_fingerprint.json").read_text())


def car_fw(eps_fw):
  out = []
  for f in FIXTURE["carFw"]:
    version = eps_fw if f["ecu"] == "eps" else f["fwVersion"].encode("latin1")
    out.append(structs.CarParams.CarFw(ecu=getattr(structs.CarParams.Ecu, f["ecu"]), address=f["address"], subAddress=f["subAddress"],
                                       fwVersion=version, bus=f["bus"], brand=f["brand"]))
  return out


def fingerprint():
  fp = {b: {} for b in range(8)}
  for bus, msgs in FIXTURE["fingerprint"].items():
    fp[int(bus)] = {int(a): n for a, n in msgs.items()}
  return fp


def accord(fw=ANGLE_FW, angle=True, alpha_long=False):
  # card: CarParams from the interface on the car's own fingerprint (car_helpers sets carFw), then the startup hook
  fw_list = car_fw(fw)
  cp = CarInterface.get_params(CAR.HONDA_ACCORD, fingerprint(), fw_list, alpha_long, False, False)
  cp.carFw = fw_list
  return CarInterface(cam.apply_angle_mode(cp, angle))


# --- detection ---

def test_image_classification():
  assert is_angle_image(ANGLE_FW) and not is_accord_eps_angle_loop_fw(ANGLE_FW)
  assert is_accord_eps_angle_loop_fw(ANGLE_LOOP_FW) and not is_angle_image(ANGLE_LOOP_FW)
  assert not is_angle_image(STOCK_FW) and not is_accord_eps_angle_loop_fw(STOCK_FW)
  assert MODIFIED_EPS_FW[CAR.HONDA_ACCORD] == (ANGLE_FW,)


@pytest.mark.parametrize("fw", [ANGLE_FW, STOCK_FW, ANGLE_LOOP_FW])
def test_fingerprints_to_the_accord(fw):
  for allow_exact in (True, False):
    assert match_fw_to_car(car_fw(fw), "", allow_exact=allow_exact, log=False)[1] == {CAR.HONDA_ACCORD}, (fw, allow_exact)


def test_real_carparams_are_a_bosch_a_accord():
  ci = accord()
  cp = ci.CP
  assert cp.carFingerprint == CAR.HONDA_ACCORD and cp.flags & HondaFlags.BOSCH
  assert not cp.flags & (HondaFlags.BOSCH_RADARLESS | HondaFlags.BOSCH_CANFD)
  assert cp.safetyConfigs[-1].safetyModel == structs.CarParams.SafetyModel.hondaBosch
  assert not cp.dashcamOnly
  bus = CanBus(cp)
  assert bus.pt == 1                         # the EPS's bus: 0x14A / 0x18F / 0x1AB (and 0x6A2-4) on comma bus 1
  fp = fingerprint()
  assert all(a in fp[1] and a not in fp[0] for a in (0x14A, 0x18F, 0x1AB))


# --- startup selection ---

@pytest.mark.parametrize("alpha_long", [False, True])
def test_angle_image_selects_angle_mode_with_profile_8(alpha_long):
  ci = accord(alpha_long=alpha_long)
  assert ci.CP.flags & HondaFlags.MEPS_ANGLE_MODE and ci.CP.flags & HondaFlags.EPS_MODIFIED
  assert ci.CP.steerControlType == structs.CarParams.SteerControlType.angle
  assert not ci.CP.flags & HondaFlags.EPS_ANGLE_LOOP_FW and not ci.CC.angle_mode   # never the angle-loop path
  param = ci.CP.safetyConfigs[-1].safetyParam
  assert PROFILE.index == 8 and (param & PROFILE_BITS) == safety_param_bits(PROFILE) == 256
  assert param & HondaSafetyFlags.MEPS_ANGLE
  assert ci.CP.steerRatio == pytest.approx(OWN_GEOMETRY[CAR.HONDA_ACCORD].steer_ratio) == pytest.approx(16.40)
  assert ci.CP.maxLateralAccel == 3.0
  assert ci.CP.steerAtStandstill and ci.CP.minSteerSpeed == -1.0
  assert ci.CC.angle_sender.profile is PROFILE and ci.CC.angle_sender.linear
  assert ci.CS.eps_cal_status.enabled and ci.CS.linear_angle.required
  assert ci.CP.openpilotLongitudinalControl == alpha_long
  assert ci.CC.CAN.lkas == (1 if alpha_long else 0)


@pytest.mark.parametrize("fw,angle", [(ANGLE_FW, False), (STOCK_FW, True)], ids=["setting_off", "stock"])
def test_setting_off_or_stock_image_is_stock_torque_mode(fw, angle):
  ci = accord(fw, angle)
  stock = accord(STOCK_FW, False)
  assert ci.CP.steerControlType == structs.CarParams.SteerControlType.torque
  assert not ci.CP.flags & (HondaFlags.MEPS_ANGLE_MODE | HondaFlags.EPS_MODIFIED | HondaFlags.EPS_ANGLE_LOOP_FW)
  assert not ci.CP.safetyConfigs[-1].safetyParam & (HondaSafetyFlags.MEPS_ANGLE | PROFILE_BITS)
  assert ci.CC.angle_sender is None and not ci.CS.eps_cal_status.enabled
  # the stock tune end to end
  assert ci.CP.steerRatio == stock.CP.steerRatio and ci.CP.safetyConfigs[-1].safetyParam == stock.CP.safetyConfigs[-1].safetyParam
  assert list(ci.CP.lateralTuning.pid.kpV) == list(stock.CP.lateralTuning.pid.kpV)
  assert ci.CP.minSteerSpeed == stock.CP.minSteerSpeed


@pytest.mark.parametrize("angle", [True, False])
def test_angle_loop_firmware_keeps_its_own_path(angle):
  # the ',' angle-loop image: the angle setpoint in STEER_TORQUE (interface.py), whatever the angle-mode setting says
  ci = accord(ANGLE_LOOP_FW, angle)
  assert ci.CP.flags & HondaFlags.EPS_ANGLE_LOOP_FW and ci.CC.angle_mode
  assert not ci.CP.flags & (HondaFlags.MEPS_ANGLE_MODE | HondaFlags.EPS_MODIFIED)
  assert not ci.CP.safetyConfigs[-1].safetyParam & (HondaSafetyFlags.MEPS_ANGLE | PROFILE_BITS)
  assert ci.CC.angle_sender is None and not ci.CS.eps_cal_status.enabled
  assert ci.CP.steerRatio == pytest.approx(ACCORD_ANGLE_LOOP_STEER_RATIO) and not ci.CP.dashcamOnly


def test_bosch_stock_aol_unchanged_by_angle_mode():
  # panda compares the Bosch word with the angle bits masked out (honda.h); openpilot's AOL qualifier does the same
  results = []
  for angle in (False, True):
    cp = accord(angle=angle).CP
    cp.alternativeExperience = 32
    results.append(stock_aol.qualified(cp))
  assert results[0] == results[1]
  cp = accord().CP
  cp.alternativeExperience = 32
  cp.safetyConfigs[-1].safetyParam = (cp.safetyConfigs[-1].safetyParam & ~PROFILE_BITS) | (2 << 13)   # wrong profile
  assert not stock_aol.qualified(cp)


# --- geometry: the Accord's own row 8 ---

def test_row_8_is_the_accords_own_model():
  own = OWN_GEOMETRY[CAR.HONDA_ACCORD]
  assert (PROFILE.steer_ratio, PROFILE.wheelbase, PROFILE.slip_factor) == (own.steer_ratio, own.wheelbase, own.slip_factor)
  for v in (5., 10., 20., 30., 40.):
    assert vm_angle_limit(v, PROFILE, accel=3.6) == pytest.approx(own_angle_limit(v, own, accel=3.6))
  assert vm_angle_limit(20., PROFILE) == pytest.approx(31.5, abs=0.1) and vm_angle_limit(30., PROFILE) == pytest.approx(18.2, abs=0.1)


# --- the EPS frames on bus 1, every 0xE4 through panda (hondaBosch) ---

@pytest.mark.parametrize("alpha_long", [False, True])
def test_carstate_angle_is_the_linear_angle_on_bus_1(alpha_long):
  car = Car(accord(alpha_long=alpha_long), wheel=-11.5)
  assert car.bus.pt == 1
  for _ in range(6):
    cs, *_ = car.step(False, 0.)
  assert car.ci.CS.linear_angle.latched and not cs.steerFaultTemporary and car.ci.CS.eps_cal_status.angle_ready
  assert cs.steeringAngleDeg == pytest.approx(-11.5, abs=0.05)


class Bus0Car(Car):
  """the EPS frames on the wrong bus (comma bus 0): neither carState nor panda's RX check may take them"""
  def frames(self):
    return [(addr, dat, 0) for addr, dat, _ in super().frames()]


def test_eps_frames_on_bus_0_never_steer():
  car = Bus0Car(accord(), wheel=2.0)
  for i in range(30):
    cs, dat, ok, _ = car.step(True, 3.)
    assert ok and not request(dat), i
  assert cs.steerFaultTemporary and not car.ci.CS.linear_angle.latched
  # and panda never takes 0x6A2 from bus 0 as its measured angle: an angle frame is blocked
  assert not SAFETY.safety_tx_hook(libsafety_py.make_CANPacket(0xE4, car.bus.lkas, bytes([0xFF, 0xEC, DRIVE, 0x00, 0x00])))


def test_reference_not_latched_holds_standby():
  # DRIVE before REF_LATCHED latches FAULT reason 3 in the EPS until the request drops: openpilot holds STANDBY until the
  # 0x6A2 latch bit (byte 6 bit 1 = ALIGNED; TVA sends REF_LATCHED in bit 2 with the same value)
  car = Car(accord(), wheel=6.0)
  car.ref_latched = 0
  for i in range(30):
    cs, dat, ok, _ = car.step(True, 3.)
    assert ok and not request(dat), i
  assert cs.steerFaultTemporary and car.ci.CS.linear_angle.fault_reason == "linear_angle_not_aligned"
  car.ref_latched = 1
  for i in range(30):
    cs, dat, ok, target = car.step(True, 3.)
    assert ok, i
    car.wheel = target
  assert request(dat) and not cs.steerFaultTemporary


def test_stale_linear_angle_faults_and_drops_the_request():
  car = Car(accord())
  for _ in range(20):
    _, dat, ok, _ = car.step(True, 2.)
    assert ok
  assert request(dat)
  car.send_lin = False
  for i in range(STALE_FRAMES + 3):
    cs, dat, ok, _ = car.step(True, 2.)
    assert ok, i
    assert request(dat) == (i < SEND_FRAMES), i
  assert cs.steerFaultTemporary and not request(dat)


@pytest.mark.parametrize("alpha_long", [False, True])
@pytest.mark.parametrize("v", [3., 10., 20., 30., 40.])
@pytest.mark.parametrize("sign", [1., -1.])
def test_sender_at_its_clamp_passes_panda(alpha_long, v, sign):
  car = Car(accord(alpha_long=alpha_long), v=v)
  lim = vm_angle_limit(v, PROFILE)
  desired = sign * min(1.2 * lim, 450.)   # 450: past the TVA end stops (~400 deg)
  for i in range(700):
    _, dat, ok, target = car.step(True, desired)
    assert ok, (v, i, target)
    car.wheel = target
  assert request(dat) and dat[2] == DRIVE
  assert abs(target) > 0.98 * min(lim, abs(desired))
  assert abs(target) <= vm_angle_limit(max(v - 1., 1.), PROFILE) + 0.1


def test_standstill_below_min_steer_speed_is_standby():
  # the Min Steer Speed setting (default 1 mph) gates every angle car: STANDBY at a stop, every frame passes
  car = Car(accord(), v=0.)
  for i in range(100):
    _, dat, ok, _ = car.step(True, 30.)
    assert ok and not request(dat), i


@pytest.mark.parametrize("v", [2.2, 10., 20.])
def test_sender_through_an_override_passes_panda(v):
  car = Car(accord(), v=v)
  plan = 0.5 * vm_angle_limit(v, PROFILE)
  wheel_max = 0.9 * vm_angle_limit(v, PROFILE)
  b2, tg = [], []
  for i in range(700):
    pressed = 150 <= i < 400
    car.wheel = min(car.wheel + 3.5, wheel_max) if pressed else car.wheel + 0.2 * (car.ci.CC.angle_sender.out_angle - car.wheel)
    _, dat, ok, target = car.step(True, plan, pressed=pressed, torque=3000. if pressed else 0.)
    assert ok, (v, i, target)
    b2.append(dat[2])
    tg.append(target)
  assert set(b2[21:]) == {DRIVE}   # DRIVE through the press: the EPS owns the override law
  assert tg[399] == pytest.approx(plan, abs=0.06) and target == pytest.approx(plan, abs=0.06)


def test_waits_for_the_wheel_inside_the_limit():
  v = 20.
  lim = vm_angle_limit(v, PROFILE)
  car = Car(accord(), v=v, wheel=lim + 20.)
  for i in range(60):
    _, dat, ok, _ = car.step(True, 0.)
    assert ok and not request(dat), i
  steered = False
  for i in range(300):
    car.wheel = max(car.wheel - 0.5, 0.)
    _, dat, ok, target = car.step(True, 0.)
    assert ok, (i, car.wheel, target)
    if request(dat):
      steered = True
      assert abs(car.wheel) <= lim + 0.5
  assert steered
