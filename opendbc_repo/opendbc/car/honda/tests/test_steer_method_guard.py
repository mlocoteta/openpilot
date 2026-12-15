"""accord-combined: CarParams -> steering method, and the mismatch guard (opendbc/car/honda/steer_method.py)."""
import pytest

from opendbc.car import gen_empty_fingerprint, structs
from opendbc.car.honda.honda_meps_angle_mode import apply_angle_mode, declare_angle_eps
from opendbc.car.honda.interface import CarInterface
from opendbc.car.honda.steer_method import NO_BOARD_FRAMES, SteerMethodGuard, cp_method
from opendbc.car.honda.torque_interceptor import TI_SAFETY_PARAM, apply_torque_interceptor
from opendbc.car.honda.values import CAR, HondaFlags, HondaSafetyFlags


def accord(method):
  """The 9G CarParams as card builds them for `method` (pedal car; card's pre-create hook order)."""
  fp = gen_empty_fingerprint()
  fp[0][0x201] = 6
  cp = CarInterface.get_params(CAR.HONDA_ACCORD_9G, fp, [], False, False, False)
  apply_torque_interceptor(cp, method == "ti")
  cp = apply_angle_mode(declare_angle_eps(cp, method == "angle"), True)
  return cp


@pytest.mark.parametrize("method", ("ti", "ssv3", "angle"))
def test_carparams_carry_exactly_one_method(method):
  cp = accord(method)
  assert cp_method(cp) == method
  param = int(cp.safetyConfigs[-1].safetyParam)
  angle = bool(int(cp.flags) & HondaFlags.MEPS_ANGLE_MODE)
  assert angle == (method == "angle")
  assert bool(param & int(HondaSafetyFlags.MEPS_ANGLE)) == (method == "angle")
  # the TI bit only without the angle bit (with it, bit 15 would be an angle profile bit)
  if method == "ti":
    assert param & TI_SAFETY_PARAM
  elif method == "ssv3":
    assert not param & TI_SAFETY_PARAM


def test_other_cars_have_no_method():
  cp = CarInterface.get_params(CAR.HONDA_CIVIC, gen_empty_fingerprint(), [], False, False, False)
  assert cp_method(cp) is None
  assert not SteerMethodGuard(cp).enabled


class Parser:
  def __init__(self, vl_all=None, vl=None):
    self.vl_all = vl_all or {}
    self.vl = vl or {}


def ssv3_parser(version=None, latched=0):
  return Parser({"SS_STATUS": {"VERSION_NUM": [] if version is None else [version]}},
                {"SS_STATUS": {"VERSION_NUM": version or 0, "ANGLE_MODE_LATCHED": latched}})


def pt_parser(status=False):
  return Parser({"STEER_STATUS": {"STEER_STATUS": [0] if status else []}})


def state():
  return structs.CarState()


@pytest.mark.parametrize("method", ("ti", "ssv3", "angle"))
def test_matching_request_is_quiet(method):
  guard = SteerMethodGuard(accord(method))
  guard.set_requested(method)
  ret = state()
  assert guard.update(ret, pt_parser(True), ssv3_parser(6)) == ""
  assert not ret.steerFaultPermanent and not ret.steerFaultTemporary


@pytest.mark.parametrize("requested, in_effect", [("ti", "ssv3"), ("angle", "ti"), ("ssv3", "angle"), ("angle", "ssv3")])
def test_mismatch_is_a_permanent_fault_with_the_reason(requested, in_effect):
  guard = SteerMethodGuard(accord(in_effect))
  guard.set_requested(requested)
  ret = state()
  text = guard.update(ret, pt_parser(True), ssv3_parser(6))
  assert ret.steerFaultPermanent and "mismatch" in text


def test_unknown_method_is_a_permanent_fault():
  guard = SteerMethodGuard(accord("ssv3"))
  guard.set_requested("invalid")
  ret = state()
  assert "Unknown steering method" in guard.update(ret, pt_parser(True), ssv3_parser(6))
  assert ret.steerFaultPermanent


def test_ssv3_without_a_board_faults_after_three_seconds_and_recovers():
  guard = SteerMethodGuard(accord("ssv3"))
  guard.set_requested("ssv3")
  for frame in range(NO_BOARD_FRAMES - 1):
    ret = state()
    assert guard.update(ret, pt_parser(False), ssv3_parser(None)) == "", frame
  ret = state()
  assert "SSV3 board not detected" in guard.update(ret, pt_parser(False), ssv3_parser(None))
  assert ret.steerFaultTemporary and not ret.steerFaultPermanent
  ret = state()
  assert guard.update(ret, pt_parser(False), ssv3_parser(6)) == ""
  assert not ret.steerFaultTemporary


def test_ssv3_latched_by_an_angle_drive_faults():
  guard = SteerMethodGuard(accord("ssv3"))
  guard.set_requested("ssv3")
  ret = state()
  assert "latched" in guard.update(ret, pt_parser(True), ssv3_parser(6, latched=1))
  assert ret.steerFaultTemporary


def test_ti_missing_is_named():
  guard = SteerMethodGuard(accord("ti"))
  guard.set_requested("ti")
  ret = state()
  assert "TI board not answering" in guard.update(ret, pt_parser(True), None, ti_missing=True)
  assert ret.steerFaultTemporary


def test_not_told_the_request_only_checks_hardware():
  guard = SteerMethodGuard(accord("angle"))
  ret = state()
  assert guard.update(ret, pt_parser(False), None) == ""
  assert not ret.steerFaultPermanent and not ret.steerFaultTemporary
