"""9th-gen Accord (T2F-L310) angle mode on the linear-angle EPS build: panda row 9 = the Accord's own model (15.435 / 2.78 /
-0.0006125, the same numbers as the image's own clamp), Nidec with alt SCM messages, and the angle image 39990+T2F+L310.

The T2F EPS has no CAN diagnostics, so there is no firmware version to read: the owner declares the angle image
(honda_meps_angle_mode.DECLARED_EPS_PARAM, default off) and the 0x6A4 build interlock decides whether anything steers. Row 9
(row 8 is the 10th-gen Accord's) is past the old 3-bit field: profile bit 3 travels in safety param bit 8 (256), an angle bit
only with the angle bit set, so row 9 = bit 8 + 1 << 13.

Same harness as the RDX (test_rdx_angle_mode.Car): the real Accord CarInterface / CarController / packer on the Accord 2017
DBC, and every 0xE4 through panda's own safety code (libsafety, hondaNidec, the angle bit and profile 9)."""
import pytest

from opendbc.car import structs
from opendbc.car.honda import honda_meps_angle_mode as cam
from opendbc.car.honda import stock_aol
from opendbc.car.honda.angle_profiles import (ANGLE_PROFILE_HI_BIT, ANGLE_PROFILES, OWN_GEOMETRY, angle_param_mask,
                                              own_angle_limit, safety_param_bits, vm_angle_limit)
from opendbc.car.honda.interface import CarInterface
from opendbc.car.honda.tests.test_modified_eps import params
from opendbc.car.honda import hondacan
from opendbc.car.honda.tests.test_rdx_angle_mode import DRIVE, SAFETY, Car, libsafety_py, request
from opendbc.car.honda.values import CAR, HondaFlags, HondaSafetyFlags

PROFILE = ANGLE_PROFILES[CAR.HONDA_ACCORD_9G]


def accord(declared=True, angle=True, car=CAR.HONDA_ACCORD_9G):
  cp = params(car, [])
  cp.carFw = []                                   # the T2F EPS answers no diagnostic query
  return CarInterface(cam.apply_angle_mode(cam.declare_angle_eps(cp, declared), angle))


# --- startup selection ---

def test_declared_image_selects_angle_mode_with_profile_8():
  ci = accord()
  assert ci.CP.flags & HondaFlags.MEPS_ANGLE_MODE and ci.CP.steerControlType == structs.CarParams.SteerControlType.angle
  assert ci.CP.flags & HondaFlags.EPS_DECLARED
  param = ci.CP.safetyConfigs[-1].safetyParam
  assert PROFILE.index == 9 and safety_param_bits(PROFILE) == ANGLE_PROFILE_HI_BIT | (1 << 13) == 8448
  assert param & HondaSafetyFlags.MEPS_ANGLE and param & ANGLE_PROFILE_HI_BIT and param & 0xE000 == 1 << 13
  assert param & HondaSafetyFlags.NIDEC_ALT                                                 # Nidec, alt SCM messages
  assert ci.CP.steerRatio == pytest.approx(OWN_GEOMETRY[CAR.HONDA_ACCORD_9G].steer_ratio)
  assert ci.CP.minSteerSpeed == -1.0 and ci.CP.steerAtStandstill
  assert ci.CC.angle_sender.profile == PROFILE and ci.CC.angle_sender.linear
  assert ci.CS.eps_cal_status.enabled and ci.CS.linear_angle.required


@pytest.mark.parametrize("declared,angle", [(False, True), (True, False)], ids=["not_declared", "setting_off"])
def test_undeclared_or_setting_off_is_stock_torque_mode(declared, angle):
  # Angle Mode defaults on fleet-wide: an Accord without the declaration (every stock 9th-gen Accord) must stay on torque
  ci = accord(declared, angle)
  assert ci.CP.steerControlType == structs.CarParams.SteerControlType.torque
  assert not ci.CP.flags & (HondaFlags.MEPS_ANGLE_MODE | HondaFlags.EPS_MODIFIED | HondaFlags.EPS_DECLARED)
  assert not ci.CP.safetyConfigs[-1].safetyParam & (HondaSafetyFlags.MEPS_ANGLE | 0xE000 | ANGLE_PROFILE_HI_BIT)
  assert ci.CC.angle_sender is None


def test_declaration_only_applies_to_cars_that_cannot_be_queried():
  ci = accord(car=CAR.HONDA_FIT)                    # the Fit's angle image is read from its firmware version, never declared
  assert not ci.CP.flags & (HondaFlags.EPS_DECLARED | HondaFlags.MEPS_ANGLE_MODE)


def test_profile_bit_8_is_an_angle_bit_only_with_the_angle_bit():
  angle = int(HondaSafetyFlags.MEPS_ANGLE)
  assert angle_param_mask(4 | angle | 256) == angle | 0xE000 | 256
  assert angle_param_mask(260) == angle | 0xE000           # the Odyssey TWN word keeps its 256
  assert 260 & ~angle_param_mask(260) == 260 and 804 & ~angle_param_mask(804) == 804


def test_nidec_stock_aol_sees_the_angle_bits_masked():
  cp_on, cp_off = accord(angle=True).CP, accord(angle=False).CP
  for cp in (cp_on, cp_off):
    cp.alternativeExperience = 32
  assert stock_aol.qualified(cp_on) == stock_aol.qualified(cp_off)
  cp_on.safetyConfigs[-1].safetyParam &= ~ANGLE_PROFILE_HI_BIT                  # profile 0: the Clarity rule, not the Accord's
  assert not stock_aol.qualified(cp_on)


# --- row 9 ---

def test_row_9_is_the_accords_own_model_and_the_eps_clamp_is_looser():
  g = OWN_GEOMETRY[CAR.HONDA_ACCORD_9G]
  assert (PROFILE.steer_ratio, PROFILE.wheelbase, PROFILE.slip_factor) == (g.steer_ratio, g.wheelbase, g.slip_factor)
  for v in (5., 10., 20., 30., 40.):
    assert vm_angle_limit(v, PROFILE) <= own_angle_limit(v, g, 3.6) + 1e-6
    assert own_angle_limit(v, g) >= 1.1 * vm_angle_limit(v, PROFILE) - 1e-6           # EPS clamp (4.0 m/s^2) / panda


# --- the 0x6A2 latch and the 0x6A4 build interlock ---

def test_carstate_angle_is_the_linear_angle():
  car = Car(accord(), wheel=-9.5)
  for _ in range(6):
    cs, *_ = car.step(False, 0.)
  assert car.ci.CS.linear_angle.latched and not cs.steerFaultTemporary and car.ci.CS.eps_cal_status.angle_ready
  assert cs.steeringAngleDeg == pytest.approx(-9.5, abs=0.05)


class StockEps(Car):
  def frames(self):
    return []     # a stock T2F EPS sends neither 0x6A4 nor 0x6A2


def test_declared_on_a_stock_eps_never_steers():
  # the declaration alone never puts a target on 0xE4
  car = StockEps(accord())
  for _ in range(40):
    cs, dat, ok, _ = car.step(True, 5.)
    assert ok and not request(dat)
  assert cs.steerFaultTemporary


# --- the sender on row 9, every frame through panda (hondaNidec, profile 9 via bit 8 + bits 15:13) ---

@pytest.mark.parametrize("v", [3., 10., 20., 30., 40.])
@pytest.mark.parametrize("sign", [1., -1.])
def test_sender_at_its_clamp_passes_panda(v, sign):
  car = Car(accord(), v=v)
  desired = sign * 1.2 * vm_angle_limit(v, PROFILE)
  for i in range(700):
    _, dat, ok, target = car.step(True, desired)
    assert ok, (v, i, target)
    car.wheel = target
  assert request(dat) and dat[2] == DRIVE
  assert abs(target) > 0.98 * vm_angle_limit(v, PROFILE)
  assert abs(target) <= vm_angle_limit(max(v - 1., 1.), PROFILE) + 0.1


@pytest.mark.parametrize("v", [5., 20., 35.])
def test_panda_refuses_a_target_past_row_9(v):
  # panda itself (profile 9 decoded from bit 8 + bits 15:13, not the sender) stops a target walked past row 9 in steps within
  # the jerk limit: the first refused target sits at row 9's angle at v - 1 m/s, the speed panda evaluates it at
  car = Car(accord(), v=v)
  for _ in range(30):
    _, dat, ok, target = car.step(True, 0.)
    car.wheel = target
  assert ok and request(dat)
  lim = vm_angle_limit(max(v - 1., 1.), PROFILE)
  deg = 0.
  while deg < 1.5 * lim:
    deg += 0.05
    car.wheel = deg
    car.step(False, 0.)                       # keeps the EPS frames (0x6A2 = wheel) and the timer moving
    msg = hondacan._create_steering_control_v3(car.ci.CC.packer, car.ci.CC.CAN, int(round(-10 * deg)), DRIVE)
    if not SAFETY.safety_tx_hook(libsafety_py.make_CANPacket(msg[0], msg[2], msg[1])):
      break
  assert deg == pytest.approx(lim, abs=0.2), (v, deg, lim)


@pytest.mark.parametrize("v", [2.2, 10., 20.])
def test_sender_through_an_override_passes_panda(v):
  car = Car(accord(), v=v)
  plan = 0.5 * vm_angle_limit(v, PROFILE)
  wheel_max = 0.9 * vm_angle_limit(v, PROFILE)
  b2 = []
  for i in range(700):
    pressed = 150 <= i < 400
    car.wheel = min(car.wheel + 3.5, wheel_max) if pressed else car.wheel + 0.2 * (car.ci.CC.angle_sender.out_angle - car.wheel)
    _, dat, ok, target = car.step(True, plan, pressed=pressed, torque=3000. if pressed else 0.)
    assert ok, (v, i, target)
    b2.append(dat[2])
  # DRIVE through the press: the EPS owns the override law (no op-side release). V15 fork side (2026-12-14): on the release,
  # the sent angle far from the wheel restarts from the wheel through one STANDBY frame; 2026-12-15 (rearm hysteresis, on
  # by default): the torque was >= 90 in the 0.1 s before that drop, so the request stays off until it has been below 60
  # for 0.5 s (here it falls to 0 at the release): one STANDBY run of ~0.5 s, then DRIVE again
  off = [i for i, b in enumerate(b2) if i >= 21 and b != DRIVE]
  assert off[0] in (400, 401) and off == list(range(off[0], off[0] + len(off))) and 50 <= len(off) <= 52, off
  assert target == pytest.approx(plan, abs=0.06)
