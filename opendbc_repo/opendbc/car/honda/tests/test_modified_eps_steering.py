"""angle-mode press detector (fixed levels), the angle-capable-EPS flag, and the VSA yaw decode."""
import pytest

from opendbc.car import Bus
from opendbc.car.common.conversions import Conversions as CV
from opendbc.car.honda import yaw_rate
from opendbc.car.honda.hondacan import CanBus
from opendbc.car.honda.interface import CarInterface
from opendbc.car import DT_CTRL
from opendbc.car.honda.modified_eps import (ANGLE_OVERRIDE_END_TORQUE, ANGLE_OVERRIDE_START_TORQUE, DEFAULT_SETTINGS, RELEASE_HOLD_S,
                                            SteeringPressedHysteresis, lane_change_nudge_torque, modified_eps,
                                            steering_pressed_threshold)
from opendbc.car.honda.values import CAR, HondaFlags
from opendbc.car.honda.yaw_rate import YawRateCalibration, get_yaw_rate_calibration


def _modified_cp(car=CAR.HONDA_CLARITY):
  CP = CarInterface.get_non_essential_params(car)
  CP.flags |= int(HondaFlags.EPS_MODIFIED)
  return CP


def _press(torques, start=2000.0, end=800.0):
  h = SteeringPressedHysteresis()
  return [h.update(t, start, end) for t in torques]


def test_a_press_starts_over_the_threshold_in_either_direction():
  assert _press([1990.0, 2010.0]) == [False, True]
  assert _press([-2010.0]) == [True]


def test_a_press_holds_through_a_dip_under_the_threshold():
  # the cut takes away the torque the driver leans on: their reading drops, but not under the release level
  assert all(_press([2100.0] + [1000.0] * 200))


def test_a_press_ends_after_the_hold_under_the_release_level():
  pressed = _press([2100.0] + [600.0] * 40)
  hold = round(RELEASE_HOLD_S / DT_CTRL)
  assert all(pressed[:hold]) and not any(pressed[hold + 1:])


def test_the_end_level_is_the_setting_and_never_above_the_start():
  assert all(_press([2100.0] + [850.0] * 40, end=900.0)[:10]) and not _press([2100.0] + [850.0] * 40, end=900.0)[-1]
  assert all(_press([2100.0] + [850.0] * 40, end=800.0))              # 850 is above the end level: still pressed
  assert not _press([2100.0] + [1900.0] * 40, end=2500.0)[-1]         # an end level above the start acts as the start


def test_angle_mode_levels_are_the_old_levels_near_centre_and_not_settings():
  # the old single 2000 setting: 0.78 x near centre in angle mode, ended under 0.4 of that
  assert ANGLE_OVERRIDE_START_TORQUE == 1560 and ANGLE_OVERRIDE_END_TORQUE == 624
  assert not hasattr(DEFAULT_SETTINGS, "override_start_torque") and not hasattr(DEFAULT_SETTINGS, "fade_up_s")
  assert set(DEFAULT_SETTINGS.__dataclass_fields__) == {"min_steer_speed_mph", "angle_rate_limit_deg_s", "dwell_limit",
                                                                "torque_mult_code", "mult_lat_scale", "cmd_lowpass",
                                                         "cmd_lowpass_hz", "boost_lever", "boost_max_speed", "boost_max_angle", "boost_b_armed", "boost_b_max_angle", "mult_min_speed", "tele_mode", "tele_source",
                                                         "tele_next", "dwell_stall_aware", "dwell_stall_rate", "stall_guard",
                                                         "stall_guard_fire_s", "fast_engage", "stuck_backoff", "arm_drop",
                                                         "zero_speed"}


def test_the_hold_restarts_when_the_torque_comes_back():
  hold = round(RELEASE_HOLD_S / DT_CTRL)
  torques = [2100.0] + [600.0] * (hold - 5) + [1000.0] + [600.0] * (hold - 5)
  assert all(_press(torques))


def test_carstate_uses_the_hysteresis_only_on_a_modified_eps():
  from opendbc.car.honda.carstate import CarState
  assert isinstance(CarState(_modified_cp()).steering_pressed_hysteresis, SteeringPressedHysteresis)
  assert not CarState(CarInterface.get_non_essential_params(CAR.HONDA_CLARITY)).modified_eps


def test_only_a_modified_eps_gets_the_threshold_and_nudge():
  stock = CarInterface.get_non_essential_params(CAR.HONDA_CLARITY)
  assert not modified_eps(stock)
  assert lane_change_nudge_torque(stock) is None

  CP = _modified_cp()
  assert not hasattr(__import__("opendbc.car.honda.carcontroller", fromlist=["CarController"]).CarController, "modified_eps_steering")
  assert steering_pressed_threshold(CP, ANGLE_OVERRIDE_START_TORQUE) == 1560
  assert steering_pressed_threshold(CP, 1840) == 1840
  assert steering_pressed_threshold(CP, 0) == 1200          # 0 keeps the stock threshold
  assert lane_change_nudge_torque(CP) == 1200


@pytest.mark.parametrize("car, frame, yaw_deg_s", [
  (CAR.HONDA_CLARITY, "989f88b60c000c72", 24.348),     # 610 counts, seeded zero 512, 0.246, +0.24 clockwise
  (CAR.HONDA_CLARITY, "645f4759f1000c62", -27.306),    # 401 counts: left turn, same route
  (CAR.HONDA_CLARITY, "7f5f4801f0000c72", -0.738),     # 509 counts: straight, 3 counts below the seeded zero
  (CAR.HONDA_CIVIC_BOSCH, "8263880e02000c57", 1.952),  # 521 counts, zero 513, 0.244 deg/s
  (CAR.HONDA_CIVIC_BOSCH, "6d638735ea000c40", -18.544),
  (CAR.HONDA_CIVIC_BOSCH, "806387ddfa000c48", 0.0),
  (CAR.HONDA_CRV_5G, "9620491a0d000c45", 22.6625),
  (CAR.HONDA_CRV_5G, "66a1071e0a000c53", -24.3775),
  (CAR.HONDA_CRV_5G, "7fa087de00000c50", 0.1225),
])
def test_honda_yaw_rate_from_vsa(car, frame, yaw_deg_s):
  CP = _modified_cp(car)   # the decode runs on modified-EPS cars only
  CI = CarInterface(CP)
  cp, bus = CI.can_parsers[Bus.pt], CanBus(CP).pt
  cp.update([(1_000_000_000, [(0x94, bytes.fromhex(frame), bus)])])  # register KINEMATICS before its first frame
  cp.vl["KINEMATICS"]
  cp.update([(1_010_000_000, [(0x94, bytes.fromhex(frame), bus)])])

  d = bytes.fromhex(frame)
  assert cp.vl["KINEMATICS"]["YAW_RATE"] == pytest.approx(((d[0] << 2 | d[1] >> 6) - 512) * 0.25)  # nominal zero
  ret = CI.CS.update(CI.can_parsers)
  assert ret.yawRate == pytest.approx(-yaw_deg_s * CV.DEG_TO_RAD)  # left-positive, like steeringAngleDeg


def test_honda_long_accel_scale():
  cp = CarInterface(CarInterface.get_non_essential_params(CAR.HONDA_CLARITY)).can_parsers[Bus.pt]
  frame = bytes.fromhex("989f88b60c000c72")   # LONG_ACCEL raw +12 (braking)
  cp.update([(1_000_000_000, [(0x94, frame, 0)])])
  cp.vl["KINEMATICS"]
  cp.update([(1_010_000_000, [(0x94, frame, 0)])])
  assert cp.vl["KINEMATICS"]["LONG_ACCEL"] == pytest.approx(12 * -0.049)


def test_yaw_rate_zero_is_learned_at_standstill():
  cal = YawRateCalibration(0.25, 508.0)
  to_dbc = lambda counts: (counts - 512.0) * 0.25  # noqa: E731
  assert cal.update(to_dbc(510.0), standstill=False) == pytest.approx(0.5)
  for _ in range(yaw_rate.SETTLE_FRAMES):
    cal.update(to_dbc(530.0), standstill=True)
  for _ in range(yaw_rate.LEARN_FRAMES - 1):
    cal.update(to_dbc(509.5), standstill=True)
  assert cal.zero == 508.0
  assert cal.update(to_dbc(509.5), standstill=True) == pytest.approx(0.0)
  assert cal.zero == pytest.approx(509.5)
  assert cal.update(to_dbc(519.5), standstill=False) == pytest.approx(2.5)
  assert cal.samples == 0


@pytest.mark.parametrize("counts, yaw_deg_s", [(-40, -9.84), (-4, -0.984), (0, 0.0), (3, 0.738), (4, 1.104), (5, 1.47), (40, 10.08)])
def test_clarity_clockwise_under_read_is_corrected(counts, yaw_deg_s):
  cal = get_yaw_rate_calibration(CAR.HONDA_CLARITY)
  assert cal.update((cal.zero + counts - 512.0) * 0.25, standstill=False) == pytest.approx(yaw_deg_s)


def test_yaw_rate_zero_rejects_a_faulted_sensor():
  cal = YawRateCalibration(0.25, 508.0)
  for _ in range(yaw_rate.SETTLE_FRAMES + yaw_rate.LEARN_FRAMES + 10):
    cal.update((530.0 - 512.0) * 0.25, standstill=True)
  assert cal.zero == 508.0


def test_stock_cars_do_not_require_the_yaw_message():
  CI = CarInterface(CarInterface.get_non_essential_params(CAR.HONDA_CLARITY))
  assert CI.CS.yaw_rate is None


def test_yaw_rate_only_on_checked_cars():
  for car in (CAR.HONDA_CLARITY, CAR.HONDA_CIVIC_BOSCH, CAR.HONDA_CRV_5G, CAR.HONDA_INSIGHT, CAR.HONDA_CIVIC):
    assert get_yaw_rate_calibration(car) is not None
  assert get_yaw_rate_calibration(CAR.HONDA_ACCORD) is None
