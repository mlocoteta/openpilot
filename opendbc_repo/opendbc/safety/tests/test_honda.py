#!/usr/bin/env python3
import unittest
import numpy as np

from opendbc.car.honda.values import HondaSafetyFlags, CAR as HONDA_CAR
from opendbc.car.honda.angle_profiles import ANGLE_PROFILES, ANGLE_PROFILE_SHIFT, safety_param_bits, vm_angle_limit
from opendbc.safety.tests.libsafety import libsafety_py
import opendbc.safety.tests.common as common
from opendbc.car.structs import CarParams
from opendbc.safety.tests.common import MAX_WRONG_COUNTERS

HONDA_N_COMMON_TX_MSGS = [[0xE4, 0], [0x194, 0], [0x1FA, 0], [0x30C, 0], [0x33D, 0]]


class Btn:
  NONE = 0
  MAIN = 1
  CANCEL = 2
  SET = 3
  RESUME = 4

# Honda safety has several different configurations tested here:
#  * Nidec
#    * normal (PCM-enable)
#    * alt SCM messages  (PCM-enable)
#  * Bosch
#    * Bosch with Longitudinal Support
#  * Bosch Radarless
#    * Bosch Radarless with Longitudinal Support


class HondaButtonEnableBase(common.CarSafetyTest):

  # override these inherited tests since we're using button enable
  def test_disable_control_allowed_from_cruise(self):
    pass

  def test_enable_control_allowed_from_cruise(self):
    pass

  def test_cruise_engaged_prev(self):
    pass

  def test_buttons_with_main_off(self):
    for btn in (Btn.SET, Btn.RESUME, Btn.CANCEL):
      self.safety.set_controls_allowed(1)
      self._rx(self._acc_state_msg(False))
      self._rx(self._button_msg(btn, main_on=False))
      self.assertFalse(self.safety.get_controls_allowed())

  def test_set_resume_buttons(self):
    """
      Both SET and RES should enter controls allowed on their falling edge.
    """
    for main_on in (True, False):
      self._rx(self._acc_state_msg(main_on))
      for btn_prev in range(8):
        for btn_cur in range(8):
          self._rx(self._button_msg(Btn.NONE))
          self.safety.set_controls_allowed(0)
          for _ in range(10):
            self._rx(self._button_msg(btn_prev))
            self.assertFalse(self.safety.get_controls_allowed())

          # should enter controls allowed on falling edge and not transitioning to cancel or main
          should_enable = (main_on and
                           btn_cur != btn_prev and
                           btn_prev in (Btn.RESUME, Btn.SET) and
                           btn_cur not in (Btn.CANCEL, Btn.MAIN))

          self._rx(self._button_msg(btn_cur, main_on=main_on))
          self.assertEqual(should_enable, self.safety.get_controls_allowed(), msg=f"{main_on=} {btn_prev=} {btn_cur=}")

  def test_main_cancel_buttons(self):
    """
      Both MAIN and CANCEL should exit controls immediately.
    """
    for btn in (Btn.MAIN, Btn.CANCEL):
      self.safety.set_controls_allowed(1)
      self._rx(self._button_msg(btn, main_on=True))
      self.assertFalse(self.safety.get_controls_allowed())

  def test_disengage_on_main(self):
    self.safety.set_controls_allowed(1)
    self._rx(self._acc_state_msg(True))
    self.assertTrue(self.safety.get_controls_allowed())
    self._rx(self._acc_state_msg(False))
    self.assertFalse(self.safety.get_controls_allowed())

  def test_rx_hook(self):

    # TODO: move this test to common
    # checksum checks
    for msg_type in ["btn", "gas", "speed"]:
      self.safety.set_controls_allowed(1)
      if msg_type == "btn":
        msg = self._button_msg(Btn.SET)
      if msg_type == "gas":
        msg = self._user_gas_msg(0)
      if msg_type == "speed":
        msg = self._speed_msg(0)
      self.assertTrue(self._rx(msg))
      if msg_type != "btn":
        msg[0].data[4] = 0  # invalidate checksum
        msg[0].data[5] = 0
        msg[0].data[6] = 0
        msg[0].data[7] = 0
        self.assertFalse(self._rx(msg))
        self.assertFalse(self.safety.get_controls_allowed())

    # counter
    # Skip every other counter to trigger counter faults.
    for i in range(MAX_WRONG_COUNTERS + 1):
      self._speed_msg(0)
      self._button_msg(Btn.SET)
      self._user_gas_msg(0)
      if i < MAX_WRONG_COUNTERS:
        self.safety.set_controls_allowed(1)
        self._rx(self._button_msg(Btn.SET))
        self._rx(self._speed_msg(0))
        self._rx(self._user_gas_msg(0))
      else:
        self.assertFalse(self._rx(self._button_msg(Btn.SET)))
        self.assertFalse(self._rx(self._speed_msg(0)))
        self.assertFalse(self._rx(self._user_gas_msg(0)))
        self.assertFalse(self.safety.get_controls_allowed())

    # restore counters for future tests with a couple of good messages
    for _ in range(2):
      self.safety.set_controls_allowed(1)
      self._rx(self._button_msg(Btn.SET, main_on=True))
      self._rx(self._speed_msg(0))
      self._rx(self._user_gas_msg(0))
    self._rx(self._button_msg(Btn.SET, main_on=True))
    self.assertTrue(self.safety.get_controls_allowed())


class HondaPcmEnableBase(common.CarSafetyTest):

  def test_buttons(self):
    """
      Buttons should only cancel in this configuration,
      since our state is tied to the PCM's cruise state.
    """
    for controls_allowed in (True, False):
      for main_on in (True, False):
        # not a valid state
        if controls_allowed and not main_on:
          continue

        for btn in (Btn.SET, Btn.RESUME, Btn.CANCEL):
          self.safety.set_controls_allowed(controls_allowed)
          self._rx(self._acc_state_msg(main_on))

          # btn + none for falling edge
          self._rx(self._button_msg(btn, main_on=main_on))
          self._rx(self._button_msg(Btn.NONE, main_on=main_on))

          if btn == Btn.CANCEL:
            self.assertFalse(self.safety.get_controls_allowed())
          else:
            self.assertEqual(controls_allowed, self.safety.get_controls_allowed())


class HondaBase(common.CarSafetyTest):
  MAX_BRAKE = 255
  PT_BUS: int | None = None  # must be set when inherited
  STEER_BUS: int | None = None  # must be set when inherited
  BUTTONS_BUS: int | None = None  # must be set when inherited, tx on this bus, rx on PT_BUS

  RELAY_MALFUNCTION_ADDRS = {0: (0xE4, 0x194)}  # STEERING_CONTROL

  def _powertrain_data_msg(self, cruise_on=None, brake_pressed=None, gas_pressed=None):
    # preserve the state
    if cruise_on is None:
      # or'd with controls allowed since the tests use it to "enable" cruise
      cruise_on = self.safety.get_cruise_engaged_prev() or self.safety.get_controls_allowed()
    if brake_pressed is None:
      brake_pressed = self.safety.get_brake_pressed_prev()
    if gas_pressed is None:
      gas_pressed = self.safety.get_gas_pressed_prev()

    values = {
      "ACC_STATUS": cruise_on,
      "BRAKE_PRESSED": brake_pressed,
      "PEDAL_GAS": gas_pressed,
    }
    return self.packer.make_can_msg_safety("POWERTRAIN_DATA", self.PT_BUS, values)

  def _pcm_status_msg(self, enable):
    return self._powertrain_data_msg(cruise_on=enable)

  def _speed_msg(self, speed):
    values = {"XMISSION_SPEED": speed}
    return self.packer.make_can_msg_safety("ENGINE_DATA", self.PT_BUS, values)

  def test_v3_angle_marker_never_in_torque_mode(self):
    # modified-EPS protocol v3 marks angle frames with 0xE4 byte 2 bits 3:2 = 3 (car/honda/meps/protocol.py); a panda in
    # torque config never sends that marker, whatever the request bit or target (an angle-config panda has its own rule)
    for allowed in (False, True):
      self.safety.set_controls_allowed(allowed)
      for sigs in ({"SET_ME_X00": 0x0C}, {"SET_ME_X00": 0x4C}, {"STEER_CONTROL_ARM": 3}, {"STEER_CONTROL_ARM": 3, "STEER_CONTROL_ARM_B6": 1}):
        try:
          msg = self.packer.make_can_msg_safety("STEERING_CONTROL", self.STEER_BUS, {"STEER_TORQUE": 0, **sigs})
        except (KeyError, AssertionError):
          continue
        if msg.addr != 0xE4 or (msg.data[2] & 0x0C) != 0x0C:
          continue
        if int(getattr(self, "SAFETY_PARAM", 0)) in (4, 36, 548) and not msg.data[2] & 0x70:
          # accord-combined: on the SSV3 words (honda_ssv3.h) byte 2 bits 0-3 are the SSV3 board's options, as on
          # accord-ti-7.1.0; the angle DRIVE frame (0x4C, bit 6) stays refused (test_honda_steer_method.py)
          continue
        self.assertFalse(self._tx(msg), (allowed, sigs))

  def _acc_state_msg(self, main_on):
    values = {"MAIN_ON": main_on}
    return self.packer.make_can_msg_safety("SCM_FEEDBACK", self.PT_BUS, values)

  def _button_msg(self, buttons, main_on=False, bus=None):
    bus = self.PT_BUS if bus is None else bus
    values = {"CRUISE_BUTTONS": buttons}
    return self.packer.make_can_msg_safety("SCM_BUTTONS", bus, values)

  def _user_brake_msg(self, brake):
    return self._powertrain_data_msg(brake_pressed=brake)

  def _user_gas_msg(self, gas):
    return self._powertrain_data_msg(gas_pressed=gas)

  def _send_steer_msg(self, steer):
    values = {"STEER_TORQUE": steer}
    return self.packer.make_can_msg_safety("STEERING_CONTROL", self.STEER_BUS, values)

  def _send_brake_msg(self, brake):
    # must be implemented when inherited
    raise NotImplementedError

  def test_disengage_on_brake(self):
    self.safety.set_controls_allowed(1)
    self._rx(self._user_brake_msg(1))
    self.assertFalse(self.safety.get_controls_allowed())

  def test_steer_safety_check(self):
    self.safety.set_controls_allowed(0)
    self.assertTrue(self._tx(self._send_steer_msg(0x0000)))
    self.assertFalse(self._tx(self._send_steer_msg(0x1000)))


class HondaBcanTurnSignalNotSentBase:
  """The B-CAN turn signal address is not a TX message outside Bosch with radar."""

  def test_bcan_turn_signal_not_allowed(self):
    self.safety.set_controls_allowed(1)
    msg = libsafety_py.make_CANPacket(0x16F118F0, 0, bytes([0x30, 0x0A, 0x0F, 0, 0, 0, 0, 0]))  # a valid Bosch start
    self.assertFalse(self._tx(msg))


# ********************* Honda Nidec **********************


class TestHondaNidecSafetyBase(HondaBase, HondaBcanTurnSignalNotSentBase):
  DBC = "honda_civic_touring_2016_can_generated"
  SAFETY_MODEL = CarParams.SafetyModel.hondaNidec

  TX_MSGS = HONDA_N_COMMON_TX_MSGS
  FWD_BLACKLISTED_ADDRS = {2: [0xE4, 0x194, 0x33D, 0x30C]}
  RELAY_MALFUNCTION_ADDRS = {0: (0xE4, 0x194, 0x33D, 0x30C)}

  PT_BUS = 0
  STEER_BUS = 0
  BUTTONS_BUS = 0

  MAX_GAS = 198

  def _send_brake_msg(self, brake, aeb_req=0, bus=0):
    values = {"COMPUTER_BRAKE": brake, "AEB_REQ_1": aeb_req}
    return self.packer.make_can_msg_safety("BRAKE_COMMAND", bus, values)

  def _rx_brake_msg(self, brake, aeb_req=0):
    return self._send_brake_msg(brake, aeb_req, bus=2)

  def _send_acc_hud_msg(self, pcm_gas, pcm_speed):
    # Used to control ACC on Nidec without pedal
    values = {"PCM_GAS": pcm_gas, "PCM_SPEED": pcm_speed}
    return self.packer.make_can_msg_safety("ACC_HUD", 0, values)

  def test_alternate_steering_address_requires_lateral_permission(self):
    for allowed in (False, True):
      self.safety.set_controls_allowed(allowed)
      for torque in (0, 1, 256, 32767, 65535):
        data = torque.to_bytes(2, "big") + bytes(2)
        msg = libsafety_py.make_CANPacket(0x194, self.STEER_BUS, data)
        self.assertEqual(allowed or torque == 0, self._tx(msg), (allowed, torque))

  def test_acc_hud_safety_check(self):
    for controls_allowed in [True, False]:
      self.safety.set_controls_allowed(controls_allowed)
      for pcm_gas in range(255):
        for pcm_speed in range(100):
          send = (controls_allowed and pcm_gas <= self.MAX_GAS) or (pcm_gas == 0 and pcm_speed == 0)
          self.assertEqual(send, self._tx(self._send_acc_hud_msg(pcm_gas, pcm_speed)))

  def test_fwd_hook(self):
    # normal operation, not forwarding AEB
    self.FWD_BLACKLISTED_ADDRS[2].append(0x1FA)
    self.safety.set_honda_fwd_brake(False)
    super().test_fwd_hook()

    # forwarding AEB brake signal
    self.FWD_BLACKLISTED_ADDRS = {2: [0xE4, 0x194, 0x33D, 0x30C]}
    self.safety.set_honda_fwd_brake(True)
    super().test_fwd_hook()

  def test_honda_fwd_brake_latching(self):
    # Shouldn't fwd stock Honda requesting brake without AEB
    self.assertTrue(self._rx(self._rx_brake_msg(self.MAX_BRAKE, aeb_req=0)))
    self.assertFalse(self.safety.get_honda_fwd_brake())

    # Now allow controls and request some brake
    openpilot_brake = round(self.MAX_BRAKE / 2.0)
    self.safety.set_controls_allowed(True)
    self.assertTrue(self._tx(self._send_brake_msg(openpilot_brake)))

    # Still shouldn't fwd stock Honda brake until it's more than openpilot's
    for stock_honda_brake in range(self.MAX_BRAKE + 1):
      self.assertTrue(self._rx(self._rx_brake_msg(stock_honda_brake, aeb_req=1)))
      should_fwd_brake = stock_honda_brake >= openpilot_brake
      self.assertEqual(should_fwd_brake, self.safety.get_honda_fwd_brake())

    # Shouldn't stop fwding until AEB event is over
    for stock_honda_brake in range(self.MAX_BRAKE + 1)[::-1]:
      self.assertTrue(self._rx(self._rx_brake_msg(stock_honda_brake, aeb_req=1)))
      self.assertTrue(self.safety.get_honda_fwd_brake())

    self.assertTrue(self._rx(self._rx_brake_msg(0, aeb_req=0)))
    self.assertFalse(self.safety.get_honda_fwd_brake())

  def test_brake_safety_check(self):
    for fwd_brake in [False, True]:
      self.safety.set_honda_fwd_brake(fwd_brake)
      for brake in np.arange(0, self.MAX_BRAKE + 10, 1):
        for controls_allowed in [True, False]:
          self.safety.set_controls_allowed(controls_allowed)
          if fwd_brake:
            send = False  # block openpilot brake msg when fwd'ing stock msg
          elif controls_allowed:
            send = self.MAX_BRAKE >= brake >= 0
          else:
            send = brake == 0
          self.assertEqual(send, self._tx(self._send_brake_msg(brake)))

  def test_block_aeb(self):
    for controls_allowed in [True, False]:
      self.safety.set_controls_allowed(controls_allowed)
      for aeb_signals in ({"AEB_REQ_1": 1}, {"AEB_REQ_2": 1}, {"AEB_STATUS": 1}):
        values = {"COMPUTER_BRAKE": 0, **aeb_signals}
        msg = self.packer.make_can_msg_safety("BRAKE_COMMAND", self.PT_BUS, values)
        self.assertFalse(self._tx(msg), msg=aeb_signals)
      self.assertTrue(self._tx(self._send_brake_msg(0)))


class TestHondaNidecPcmSafety(HondaPcmEnableBase, TestHondaNidecSafetyBase):
  """
    Covers the Honda Nidec safety mode
  """

  # Nidec doesn't disengage on falling edge of cruise. See comment in safety_honda.h
  def test_disable_control_allowed_from_cruise(self):
    pass


class TestHondaNidecHybridSafety(TestHondaNidecPcmSafety):
  """
    Nidec hybrids (Clarity) carry the brake in COMPUTER_BRAKE_HYBRID. Every inherited brake test runs with the
    brake in that field; safety checks the larger of the two fields, so no hybrid safety param is needed.
  """

  def _send_brake_msg(self, brake, aeb_req=0, bus=0):
    values = {"COMPUTER_BRAKE_HYBRID": brake, "AEB_REQ_1": aeb_req}
    return self.packer.make_can_msg_safety("BRAKE_COMMAND", bus, values)

  # the hybrid field may reach the stock ACC camera's ceiling; COMPUTER_BRAKE keeps the Nidec 255
  MAX_BRAKE = 320
  MAX_STANDARD_BRAKE = 255

  def test_each_brake_field_has_its_own_limit(self):
    self.safety.set_controls_allowed(True)
    std, hyb = self.MAX_STANDARD_BRAKE, self.MAX_BRAKE
    for standard, hybrid, ok in ((std, 0, True), (0, hyb, True), (std + 1, 0, False), (0, hyb + 1, False),
                                 (std, hyb, True), (std + 1, hyb, False), (0, 300, True)):
      values = {"COMPUTER_BRAKE": standard, "COMPUTER_BRAKE_HYBRID": hybrid}
      msg = self.packer.make_can_msg_safety("BRAKE_COMMAND", self.PT_BUS, values)
      self.assertEqual(ok, self._tx(msg), msg=(standard, hybrid))

  def test_hybrid_brake_needs_controls_allowed(self):
    self.safety.set_controls_allowed(False)
    self.assertFalse(self._tx(self._send_brake_msg(1)))
    self.assertTrue(self._tx(self._send_brake_msg(0)))


class _HondaAngleStandardTests:
  """
    The standard angle harness (common.AngleSteeringSafetyTest: test_rt_limits, test_angle_cmd_when_enabled's boundary
    sweep, test_angle_violation) for the Honda rule's own frame format: steering = v3 DRIVE 0x4C (build 0x15 never yields; YIELD 0x0C and 0x4D are blocked) with byte 3 = 0,
    STANDBY = 0x0D with target 0. Mixed into every Honda angle class; needs _start, _lim, _step, _v3_msg, _meas_msg.
  """
  SWEEP_SPEEDS = (1.5, 3., 5., 8., 10., 12., 15., 20., 25., 30., 40.)   # the EPS jump table knots and the limit table's ends
  RT_MAX_MSGS = int(100 * common.RT_INTERVAL / 1e6 * 1.2 + 1)           # the standard's 1.2x buffer at 100 Hz: 31

  def _refresh(self, meas):
    self._rx(self._meas_msg(meas))

  def test_rt_limits(self):
    # the standard test_rt_limits at 100 Hz: steering frames per 250 ms window, all else valid (target = the wheel)
    for b2 in (0x4C,):
      self._start(0, 10.)
      for i in range(self.RT_MAX_MSGS * 2):
        self.assertEqual(i <= self.RT_MAX_MSGS, self._tx(self._v3_msg(0, b2)), (b2, i))
      # one under the interval does nothing (the wheel stays fresh: only the real-time window can block)
      self.safety.set_timer(1_000_000 + common.RT_INTERVAL - 1)
      self._refresh(0)
      for _ in range(5):
        self.assertFalse(self._tx(self._v3_msg(0, b2)))
      # at the interval one frame is still over the count, then the window starts over
      self.safety.set_timer(1_000_000 + common.RT_INTERVAL)
      self._refresh(0)
      self.assertFalse(self._tx(self._v3_msg(0, b2)))
      for _ in range(5):
        self.assertTrue(self._tx(self._v3_msg(0, b2)))

  def test_rt_sustained_stream_faster_than_100hz_blocked(self):
    # a 200 Hz stream moving by one step per frame (every frame inside the per-frame limits) is blocked in its window,
    # a 100 Hz stream of the same frames is never blocked
    for v in (3., 10., 20.):
      step = self._step(v) - 1
      for period_us, blocked in ((10_000, False), (5_000, True)):
        self._start(0, v)
        now, passed = 1_000_000, []
        for i in range(120):
          now += period_us
          self.safety.set_timer(now)
          self._refresh(0)
          passed.append(self._tx(self._v3_msg(step * (i % 2), 0x4C)))
        self.assertEqual(not all(passed), blocked, (v, period_us))
        if blocked:
          self.assertTrue(all(passed[:self.RT_MAX_MSGS]), v)         # up to the count it is a legal stream
          self.assertFalse(passed[self.RT_MAX_MSGS + 1], v)          # then the window blocks it

  def test_rt_window_counts_only_steering_and_resets_when_not_steering(self):
    self._start(0, 10.)
    for _ in range(100):                                              # STANDBY frames are not counted
      self.assertTrue(self._tx(self._v3_msg(0, 0x0D)))
    for _ in range(20):
      self.assertTrue(self._tx(self._v3_msg(0, 0x4C)))
    self.assertTrue(self._tx(self._v3_msg(0, 0x0D)))                  # not steering: the window starts over
    for _ in range(20):
      self.assertTrue(self._tx(self._v3_msg(0, 0x4C)))              # 40 frames in one timestamp, passes only with the reset
    for _ in range(self.RT_MAX_MSGS):
      self._tx(self._v3_msg(0, 0x4C))
    self.assertFalse(self._tx(self._v3_msg(0, 0x4C)))                 # every DRIVE frame counts
    self.safety.set_controls_allowed(False)                           # no lateral: blocked and the window is reset too
    self.assertFalse(self._tx(self._v3_msg(0, 0x4C)))
    self._start(0, 10.)
    for i in range(self.RT_MAX_MSGS + 1):
      self.assertTrue(self._tx(self._v3_msg(0, 0x4C)), i)

  def test_angle_cmd_boundary_sweep(self):
    # test_angle_cmd_when_enabled: at each speed, both signs: the step from the wheel and the 3.6 m/s^2 limit pass exactly
    # at their value and fail one count over (the limit's frame measured one step inside it)
    for v in self.SWEEP_SPEEDS:
      lim, step = self._lim(v), self._step(v)
      for sign in (1, -1):
        for meas in (0, sign * (lim // 3), sign * (lim - step)):
          # the step boundary (inside the limit)
          for delta, ok in ((step, True), (step + 1, False), (-step, True), (-step - 1, False)):
            target = meas + delta
            if abs(target) > lim:
              continue
            self._start(meas, v)
            self.assertEqual(ok, self._tx(self._v3_msg(target, 0x4C)), (v, meas, target))
        # the limit boundary: the wheel one step inside it
        self._start(sign * (lim - step), v)
        self.assertTrue(self._tx(self._v3_msg(sign * lim, 0x4C)), (v, sign))
        self._start(sign * (lim - step), v)
        self.assertFalse(self._tx(self._v3_msg(sign * (lim + 1), 0x4C)), (v, sign))

  def test_angle_cmd_boundary_from_last_target(self):
    # the same step boundary from the last target (a second DRIVE frame), both frame types
    for v in self.SWEEP_SPEEDS:
      step = self._step(v)
      for b2 in (0x4C,):
        for last in (0, step, -step):
          self._start(0, v)
          self.assertTrue(self._tx(self._v3_msg(last, b2)), (v, last))
          self.assertTrue(self._tx(self._v3_msg(last + step, b2)), (v, last))
          self._start(0, v)
          self.assertTrue(self._tx(self._v3_msg(last, b2)), (v, last))
          self.assertFalse(self._tx(self._v3_msg(last + step + 1, b2)), (v, last))

  def test_angle_violation_blocked_until_reset(self):
    # test_angle_violation: after a violation the target is measured from the wheel again; the same target stays blocked
    # (it would have passed from the last target) until a non-steering frame resets, then it passes only near the wheel
    for v in (3., 10., 20.):
      step = self._step(v)
      for b2 in (0x4C,):
        self._start(0, v)
        self.assertTrue(self._tx(self._v3_msg(step, b2)))
        bad = 3 * step
        self.assertFalse(self._tx(self._v3_msg(bad, b2)), v)
        for _ in range(3):
          self.assertFalse(self._tx(self._v3_msg(bad, b2)), v)       # repeated: still blocked
        self.assertFalse(self._tx(self._v3_msg(2 * step + 1, b2)), v)
        self.assertTrue(self._tx(self._v3_msg(0x00, 0x0D)))           # reset
        self.assertFalse(self._tx(self._v3_msg(bad, b2)), v)
        self.assertTrue(self._tx(self._v3_msg(0, 0x0D)))
        self.assertTrue(self._tx(self._v3_msg(step, b2)), v)          # back within a step of the wheel
        self.assertTrue(self._tx(self._v3_msg(2 * step, b2)), v)


def _advance(test, dt_us=10_000):
  # one 100 Hz control frame later (the angle rule's real-time window counts steering frames per 250 ms); _start resets
  # the clock to 1 s
  test._now = getattr(test, "_now", 1_000_000) + dt_us
  test.safety.set_timer(test._now)


class TestHondaNidecClarityAngleSafety(_HondaAngleStandardTests, TestHondaNidecHybridSafety):
  """
    Clarity on the angle-mode EPS build (safety bit MEPS_ANGLE), protocol v3: 0xE4 bytes 0-1 are an angle target
    (0x14A raw, 0.1 deg) in an angle frame (byte 2 bits 3:2 = 3 with the request bit 0; 0x4C DRIVE, YIELD 0x0C is blocked); STANDBY
    (0x0D, target 0) while not steering; byte 3 always 0. Every Nidec hybrid test still runs; the angle rule only
    tightens 0xE4.
  """
  DBC = "honda_clarity_hybrid_2018_can_generated"
  SAFETY_PARAM = HondaSafetyFlags.MEPS_ANGLE
  LINEAR = False          # linear-angle EPS (0x6A2, build 0x0C on): see TestHondaNidecClarityLinearAngleSafety
  ANGLE_MAX_CAN = 5001    # panda's cap + 1 (0.1 deg)

  # EPS jump threshold (honda.h), speed m/s -> 0.1 deg per frame
  JUMP = ([0., 5., 8., 10., 12., 15., 20., 25., 30.], [40, 40, 31, 25, 19, 10, 10, 10, 10])

  @staticmethod
  def _b2(request, payload):
    # request and payload: a v3 DRIVE frame; neither: STANDBY; one alone: the retired v2 bits (bit 7 / bit 5), no marker
    if request and payload:
      return 0x4C
    if not request and not payload:
      return 0x0D
    return (0x80 if request else 0) | (0x20 if payload else 0)

  def _angle_msg(self, target, request=True, payload=True, byte3=0):
    b2 = self._b2(request, payload)
    values = {"STEER_TORQUE": target, "STEER_TORQUE_REQUEST": (b2 >> 7) & 1, "SET_ME_X00": b2 & 0x7F, "SET_ME_X00_2": byte3}
    return self.packer.make_can_msg_safety("STEERING_CONTROL", self.STEER_BUS, values)

  def _sender_msg(self, raw, sent):
    # what CarController sends from the sender's output (meps/protocol.py): DRIVE while steering, else STANDBY (never YIELD)
    return self._v3_msg(raw if sent else 0, 0x4C if sent else 0x0D)

  def _set_meas(self, raw, checksum_ok=True):
    for _ in range(6):
      corrupt = None if checksum_ok else (lambda m: (m[0], m[1][:7] + bytes([m[1][7] ^ 0x01]), m[2]))
      self._rx(self.packer.make_can_msg_safety("STEERING_SENSORS", self.PT_BUS, {"STEER_ANGLE": -raw / 10.}, fix_checksum=corrupt))

  def _set_speed(self, v_ms):
    for _ in range(6):
      self._rx(self._speed_msg(v_ms * 3.6))

  def _meas_msg(self, raw):
    # one measured-angle frame: 0x14A here, 0x6A2 on a linear-angle EPS
    return self.packer.make_can_msg_safety("STEERING_SENSORS", self.PT_BUS, {"STEER_ANGLE": -raw / 10.})

  def _std(self, v_ms):
    from opendbc.car.honda import honda_meps_angle_mode as cam
    return cam.std_angle_limit(v_ms, self.LINEAR)

  def _v3_msg(self, target, b2):
    # protocol v3: byte 2 = DRIVE 0x4C or STANDBY 0x0D (any other value is for the blocked cases), request 0, byte 3 0
    values = {"STEER_TORQUE": target, "STEER_TORQUE_REQUEST": (b2 >> 7) & 1, "SET_ME_X00": b2 & 0x7F, "SET_ME_X00_2": 0}
    return self.packer.make_can_msg_safety("STEERING_CONTROL", self.STEER_BUS, values)

  def test_v3_standby_always_allowed_and_angle_frames_need_lateral(self):
    for allowed in (False, True):
      self.safety.set_controls_allowed(allowed)
      self.assertTrue(self._tx(self._v3_msg(0, 0x0D)))
      self.assertFalse(self._tx(self._v3_msg(0, 0x4D)))          # only 0x0D is STANDBY
      self.assertFalse(self._tx(self._v3_msg(10, 0x0D)))         # STANDBY carries no target
    self.safety.set_controls_allowed(False)
    for b2 in (0x4C,):
      self.assertFalse(self._tx(self._v3_msg(0, b2)), b2)          # no angle frame without lateral, even target 0

  def test_v3_malformed_marker_blocked(self):
    self._start(0, 20.)
    for b2 in (0x0E, 0x0F, 0x1C, 0x2C, 0x3C, 0x5C, 0x8C, 0xCC, 0x8D):
      self.assertFalse(self._tx(self._v3_msg(0, b2)), hex(b2))

  def test_v3_byte3_must_be_zero(self):
    self._start(0, 20.)
    values = {"STEER_TORQUE": 0, "STEER_TORQUE_REQUEST": 0, "SET_ME_X00": 0x4C, "SET_ME_X00_2": 0xF1}
    self.assertFalse(self._tx(self.packer.make_can_msg_safety("STEERING_CONTROL", self.STEER_BUS, values)))

  def test_v3_angle_frames_get_the_angle_rule(self):
    for b2 in (0x4C,):
      self._start(0, 20.)
      step = self._step(20.)
      self.assertTrue(self._tx(self._v3_msg(0, 0x0D)))             # not steering: the next target starts from the wheel
      self.assertTrue(self._tx(self._v3_msg(0, b2)))
      self.assertTrue(self._tx(self._v3_msg(step, b2)))
      self.assertFalse(self._tx(self._v3_msg(step + 2 * step + 1, b2)), b2)   # over one jerk step
      self.assertFalse(self._tx(self._v3_msg(self._lim(20.) + 10, b2)))       # over the 3.6 m/s^2 angle

  def _alim(self, v_ms):
    from opendbc.car.honda import honda_meps_angle_mode as cam
    return cam.angle_limit(v_ms, self.LINEAR)

  def _sender(self):
    from opendbc.car.honda import honda_meps_angle_mode as cam
    sender = cam.AngleModeSender()
    sender.linear = self.LINEAR
    return sender

  def _lim(self, v_ms):
    # panda's 3.6 m/s^2 angle at speed - 1 m/s (0.1 deg), the same function the sender uses at its own speed
    return int(self._std(max(v_ms - 1., 1.)) * 10 + 1)

  def _step(self, v_ms):
    s = max(v_ms - 1., 1.)
    return int(min(self._std(s) * 10 / 100., float(np.interp(s, *self.JUMP))) + 1)

  def _start(self, meas=0, v_ms=10., allowed=True):
    self._now = 1_000_000
    self.safety.set_timer(1_000_000)
    self.safety.set_controls_allowed(allowed)
    self._set_speed(v_ms)
    self._set_meas(meas)
    self.assertTrue(self._tx(self._angle_msg(0, False, False)))   # not steering: the next target starts from the wheel
    self.safety.set_controls_allowed(allowed)

  def test_angle_frames_need_lateral(self):
    # the audit's case: a target of 0 with request + payload is "steer to centre", not "no torque"
    self._start(allowed=False)
    for target, request, payload in ((0, True, True), (0, True, False), (0, False, True), (100, False, False), (100, True, True)):
      self.assertFalse(self._tx(self._angle_msg(target, request, payload)), (target, request, payload))
    self.assertTrue(self._tx(self._angle_msg(0, False, False)))      # STANDBY
    self.assertFalse(self._tx(self._angle_msg(0, False, False, byte3=0xF1)))   # byte 3 is always 0

  def test_inactive_frame_is_standby_or_zero(self):
    self._start()
    self.assertFalse(self._tx(self._angle_msg(0, True, False)))      # the request bit
    self.assertFalse(self._tx(self._angle_msg(0, False, True)))      # the retired payload bit
    self.assertFalse(self._tx(self._angle_msg(100, False, False)))   # STANDBY carries no target
    self.assertTrue(self._tx(self._angle_msg(0, False, False)))
    self.assertTrue(self._tx(self._v3_msg(0, 0x00)))                 # an all-zero frame (no marker) passes too
    self.assertFalse(self._tx(self._v3_msg(100, 0x00)))              # a torque word on an angle car

  def test_first_target_within_one_step_of_the_wheel(self):
    for v in (3., 10., 21.):
      step = self._step(v)
      for meas in (-100, 0, 150):
        for offset, ok in ((0, True), (step, True), (-step, True), (step + 1, False), (-step - 1, False), (900, False)):
          self._start(meas, v)
          self.assertEqual(ok, self._tx(self._angle_msg(meas + offset)), (v, meas, offset))

  def test_step_limit_by_speed(self):
    for v in (0., 3., 6., 9., 11., 13., 16., 21., 31., 40.):
      step = self._step(v)
      for sign in (1, -1):
        self._start(0, v)
        self.assertTrue(self._tx(self._angle_msg(0)))
        self.assertTrue(self._tx(self._angle_msg(sign * step)), (v, step))
        self.assertFalse(self._tx(self._angle_msg(sign * (2 * step + 1))), (v, step))
        # after a violation the last target is the measured angle: the next one starts from the wheel
        self.assertFalse(self._tx(self._angle_msg(sign * (step + 1))))
        self.assertTrue(self._tx(self._angle_msg(sign * step)))

  def test_jerk_step_is_the_standard_rate(self):
    # 3.6 m/s^3 = the 3.6 m/s^2 angle per second; at 21 m/s (panda speed 20) that is 31.8 deg/s, 0.318 deg per frame
    self.assertEqual(self._step(21.), 4)
    self.assertEqual(self._step(3.), 41)    # low speed: the EPS jump threshold (4 deg/frame) is tighter

  def test_lateral_accel_limit(self):
    # absolute: no exemption for moving back in or for an engage at the wheel
    for v in (1., 2., 6., 11., 17., 21., 31., 40.):
      lim = self._lim(v)
      self.assertLessEqual(lim, self.ANGLE_MAX_CAN)
      for b2 in (0x4C,):
        self._start(lim, v)
        self.assertTrue(self._tx(self._v3_msg(lim, b2)), (v, lim))
        self.assertFalse(self._tx(self._v3_msg(lim + 1, b2)), (v, lim))
        self._start(-lim - 5, v)
        self.assertFalse(self._tx(self._v3_msg(-lim - 5, b2)), (v, lim))   # engage beyond the limit
        self.assertFalse(self._tx(self._v3_msg(-lim - 2, b2)), (v, lim))   # moving back in, still beyond

  def test_limit_numbers(self):
    # 0.9 x angle_ref AMAX: 31.8 deg at 20 m/s, 18.4 at 30; 1/v^2 outside 5-30 m/s; capped at 500 deg
    self.assertEqual(self._lim(21.), 318)
    self.assertEqual(self._lim(31.), 184)
    self.assertEqual(self._lim(41.), int(183.6 * 900 / 1600 + 1))
    self.assertEqual(self._lim(5.), int(3411 * 25 / 16 + 1) if 3411 * 25 / 16 < 5000 else 5001)
    self.assertEqual(self._lim(2.), 5001)

  def test_held_target_as_the_limit_shrinks(self):
    lim10 = self._lim(10.)
    self._start(lim10 - 5, 10.)
    for _ in range(200):
      _advance(self)
      self._rx(self._meas_msg(lim10 - 5))
      self.assertTrue(self._tx(self._angle_msg(lim10 - 5)))
    self._set_speed(30.)
    self._set_meas(lim10 - 5)
    self.assertFalse(self._tx(self._angle_msg(lim10 - 5)))

  def test_drift_never_passes_the_limit(self):
    # closed loop: the wheel follows every target that passes; a target drifting at the jerk step goes no further
    # than the limit, and blocked frames never let it restart beyond it (review R-1)
    v = 21.
    lim, step = self._lim(v), self._step(v)
    self._start(0, v)
    target = wheel = 0
    for _ in range(300):
      target += step - 1
      _advance(self)
      if self._tx(self._angle_msg(target)):
        wheel = target
      else:
        target = wheel
      self._set_meas(wheel)
    self.assertLessEqual(wheel, lim)
    self.assertGreater(wheel, lim - step)

  def test_stale_or_invalid_measured_angle(self):
    self._start(100)
    self.safety.set_timer(1_000_000 + 50_000)
    self.assertTrue(self._tx(self._angle_msg(100)))
    self.safety.set_timer(1_000_000 + 50_001)
    self.assertFalse(self._tx(self._angle_msg(100)))
    self.assertTrue(self._tx(self._angle_msg(0, False, False)))
    # a 0x14A with a bad checksum fails its RX check: it neither refreshes nor moves the measured angle
    self._set_meas(500, checksum_ok=False)
    self.safety.set_controls_allowed(True)
    self.assertFalse(self._tx(self._angle_msg(500)))
    self._set_meas(500)
    self.safety.set_controls_allowed(True)
    self.assertTrue(self._tx(self._angle_msg(0, False, False)))
    self.assertTrue(self._tx(self._angle_msg(500)))

  def test_sender_at_its_clamp_passes(self):
    # openpilot's own sender asked for more than its clamp, with the wheel at the last target: panda must pass every frame
    from opendbc.car.honda import honda_meps_angle_mode as cam
    for v in (3., 10., 15., 20., 30., 40.):
      for sign in (1., -1.):
        self._start(0, v)
        sender, meas = self._sender(), 0
        desired = sign * 1.2 * self._std(v)   # op degrees; raw = -10 x deg
        for i in range(600):
          raw, req = sender.update(True, desired, -meas / 10., v, True, 0.0, cam.ENGAGE_S)
          _advance(self)
          self.assertTrue(self._tx(self._sender_msg(raw, req)), (v, i, raw))
          meas = raw
          self._set_meas(meas)
        self.assertGreater(abs(raw), 0.98 * self._alim(v) * 10, v)   # it reached the clamp

  def test_sender_through_an_override_passes(self):
    # build 0x15 never yields: the sender keeps sending DRIVE with the plan as the target while the driver turns the wheel away
    # at 350 deg/s, holds it there (past panda's 3.6 m/s^2 angle too) and unwinds after the release; panda passes every frame
    from opendbc.car.honda import honda_meps_angle_mode as cam
    for v in (2.2, 10., 20.):
      self._start(0, v)
      sender, wheel, plan = self._sender(), 0., 0.5 * self._alim(v)
      for i in range(1000):
        pressed = 100 <= i < 400
        if pressed:
          wheel = min(wheel + 3.5, 450.)                  # the driver turns away
        elif i < 600:
          wheel *= 0.98                                   # released: the driver unwinds
        else:
          wheel += 0.2 * (sender.out_angle - wheel)       # the wheel follows the target
        self._set_meas(int(-10 * wheel))
        raw, req = sender.update(True, plan, wheel, v, True, 0., cam.ENGAGE_FADE_S)
        _advance(self)
        self.assertTrue(req)
        self.assertTrue(self._tx(self._sender_msg(raw, req)), (v, i, raw, wheel))
      self.assertAlmostEqual(raw / -10., plan, delta=0.06)   # still the plan after the release

  def test_yield_frames_are_blocked(self):
    # build 0x15 never sends YIELD (byte 2 = 0x0C): panda blocks it, with or without lateral, any target, in the middle of a
    # DRIVE stream too; the next DRIVE frame then has to start from the wheel again
    v = 10.
    step = self._step(v)
    self.safety.set_controls_allowed(False)
    for target in (0, step, -step, 123):
      self.assertFalse(self._tx(self._v3_msg(target, 0x0C)), target)
    self._start(0, v)
    for target in (0, step, -step, 2 * step, self._lim(v)):
      self.assertFalse(self._tx(self._v3_msg(target, 0x0C)), target)
    self._start(0, v)
    self.assertTrue(self._tx(self._v3_msg(0, 0x4C)))
    self.assertTrue(self._tx(self._v3_msg(step, 0x4C)))
    self.assertFalse(self._tx(self._v3_msg(step, 0x0C)))         # YIELD in the stream: even at the last target
    self.assertFalse(self._tx(self._v3_msg(0, 0x0C)))            # even at the wheel
    self.assertTrue(self._tx(self._v3_msg(0, 0x0D)))             # STANDBY resets, then DRIVE from the wheel passes
    self.assertTrue(self._tx(self._v3_msg(0, 0x4C)))

  def test_first_target_window_is_the_recent_wheel_samples(self):
    # from the wheel = within one step of any of the last 6 0x14A samples (the standard's inactive check window)
    v = 21.
    step = self._step(v)
    self._start(0, v)
    for meas in (0, 30, 60, 90, 120, 150):      # wheel moving 3 deg per sample
      self._rx(self._meas_msg(meas))
    for target, ok in ((-step, True), (150 + step, True), (75, True), (-step - 1, False), (150 + step + 1, False)):
      self.assertTrue(self._tx(self._angle_msg(0, False, False)))
      self.assertEqual(self._tx(self._angle_msg(target)), ok, target)

  def test_sender_engage_with_the_wheel_moving(self):
    # review Q-1: the request rises while the wheel is turning; openpilot sees the angle 1-2 frames late (carState is
    # 10-20 ms older than the newest 0x14A). After 0.3 s the wheel follows what passes. Every frame must pass.
    for v in (10., 20., 30.):
      for rate in (20., 60.):
        for lag in (1, 2):
          self._start(0, v)
          sender, hist, wheel = self._sender(), [0.] * 3, 0.
          for i in range(130):
            if i < 30:
              wheel += rate * 0.01
            hist = [wheel] + hist[:2]
            # one 0x14A per 10 ms frame, as on the car
            self._rx(self._meas_msg(round(10 * wheel)))
            raw, req = sender.update(True, 0., hist[lag], v, True, rate if i < 30 else 0., 0.)
            _advance(self)
            self.assertTrue(self._tx(self._sender_msg(raw, req)), (v, rate, lag, i))
            if i >= 30:
              wheel = raw / -10.

  def test_sender_waits_for_the_wheel_inside_the_limit(self):
    # review Q-2: engaging in a tight turn with the wheel beyond the 3.6 m/s^2 angle: openpilot holds the request
    # down (STANDBY frames, which pass) until the wheel comes inside, then engages at the wheel
    for v, start in ((8., 180.), (7., 230.), (12., 80.)):
      lim = self._std(v)
      start = max(start, 1.05 * lim)          # beyond the limit in this class's units (unchanged for 0x14A)
      self.assertGreater(start, lim)
      self._start(0, v)
      sender, wheel, engaged = self._sender(), start, False
      for i in range(400):
        wheel = max(wheel - 0.5, 0.5 * lim)     # the driver unwinds at 50 deg/s
        self._set_meas(int(-10 * wheel))
        raw, req = sender.update(True, 0.5 * lim, wheel, v, True, -50., 0.)
        _advance(self)
        self.assertTrue(self._tx(self._sender_msg(raw, req)), (v, i, wheel, raw))
        if req:
          self.assertLessEqual(abs(raw) / 10., lim + 0.06)
        else:
          self.assertGreater(wheel, lim)
        engaged = engaged or req
      self.assertTrue(engaged)

  def test_protocol_v2_frames_are_blocked(self):
    # protocol v2 (request + payload bit, byte 3 MODE / AUTH) is retired: never allowed, even at the wheel with lateral on
    def frame(target, request, payload, byte3):
      values = {"STEER_TORQUE": target, "STEER_TORQUE_REQUEST": request, "SET_ME_X00": 0x20 if payload else 0, "SET_ME_X00_2": byte3}
      return self.packer.make_can_msg_safety("STEERING_CONTROL", self.STEER_BUS, values)
    for b3 in (0x01, 0x71, 0xF1, 0x00):
      self._start(0, 21.)
      self.assertFalse(self._tx(frame(0, True, True, b3)), hex(b3))            # v2 angle frame at the wheel
      self.assertFalse(self._tx(frame(0, True, False, b3)), hex(b3))           # request alone
      self.assertEqual(self._tx(frame(0, False, False, b3)), b3 == 0, hex(b3))   # v2 idle: only with byte 3 zero

  def test_no_measured_angle_after_init(self):
    self.safety.set_timer(1_000_000)
    self.safety.set_controls_allowed(True)
    self._set_speed(10.)
    self.assertFalse(self._tx(self._angle_msg(0)))


class TestHondaNidecClarityLinearAngleSafety(TestHondaNidecClarityAngleSafety):
  """
    Clarity on a linear-angle EPS build (0x0C on): the first valid 0x6A2 EPS_LINEAR_ANGLE latches linear mode; the target
    and the measured angle are the rack-linear angle and the limits are the same physical limits in linear units. Every
    test of the 0x14A rule runs again here with the measured angle sent on 0x6A2.
  """
  LINEAR = True
  ANGLE_MAX_CAN = 5785

  def _lin_msg(self, raw, counter=None, corrupt=False):
    values = {"LINEAR_ANGLE": -raw / 10., "PUBLISHED_ANGLE": -raw / 10.}
    if counter is not None:
      values["COUNTER"] = counter
    fix = (lambda m: (m[0], m[1][:7] + bytes([m[1][7] ^ 0x01]), m[2])) if corrupt else None
    return self.packer.make_can_msg_safety("EPS_LINEAR_ANGLE", self.PT_BUS, values, fix_checksum=fix)

  def _set_meas(self, raw, checksum_ok=True):
    for _ in range(6):
      self._rx(self._lin_msg(raw, corrupt=not checksum_ok))

  def _meas_msg(self, raw):
    return self._lin_msg(raw)

  def _set_true(self, raw):
    for _ in range(6):
      self._rx(self.packer.make_can_msg_safety("STEERING_SENSORS", self.PT_BUS, {"STEER_ANGLE": -raw / 10.}))

  def test_limit_numbers(self):
    # the published limits through the firmware VGR map: 31.5 deg at 20 m/s (published 31.8), 18.2 at 30 (18.4),
    # 390 at 5 (341); the 500 deg published cap is 578.4 linear
    # then scaled by the car-to-car spread (1 + 0.00049 v^2) / (1 + 0.00062 v^2): -4 % at 20 m/s, -7.5 % at 30
    self.assertEqual(self._lim(21.), 302)
    self.assertEqual(self._lim(31.), 168)
    self.assertEqual(self._lim(6.), 3889)
    self.assertEqual(self._lim(2.), 5783)                # 578.3 deg at 1 m/s, just under the 578.4 cap

  def test_limit_above_the_table(self):
    # past the linear table's last knot (80 m/s at panda speed) the limit continues as 1/v^2 from it
    for v in (85., 101.):
      lim = self._lim(v)
      self._start(lim, v)
      self.assertTrue(self._tx(self._angle_msg(lim)), (v, lim))
      self.assertFalse(self._tx(self._angle_msg(lim + 1)), (v, lim))

  def test_latched_linear_ignores_the_published_angle(self):
    self._start(0, 10.)
    self._set_true(900)                                 # 0x14A no longer moves the measured window
    self.assertFalse(self._tx(self._angle_msg(900)))
    self.assertTrue(self._tx(self._angle_msg(0, False, False)))
    self.assertTrue(self._tx(self._angle_msg(0)))

  def test_stale_linear_angle_blocks_even_with_0x14a(self):
    self._start(100, 10.)
    self.safety.set_timer(1_000_000 + 50_000)
    self.assertTrue(self._tx(self._angle_msg(100)))
    self.safety.set_timer(1_000_000 + 50_001)
    self._set_true(100)                                 # a fresh 0x14A does not stand in for 0x6A2
    self.assertFalse(self._tx(self._angle_msg(100)))

  def test_bad_checksum_never_latches(self):
    v = 6.
    from opendbc.car.honda import honda_meps_angle_mode as cam
    pub = int(cam.std_angle_limit(v - 1.) * 10 + 1)     # the published-rule limit (0x14A mode)
    self.safety.set_timer(1_000_000)
    self.safety.set_controls_allowed(True)
    self._set_speed(v)
    for _ in range(6):
      self._rx(self._lin_msg(pub + 50, corrupt=True))   # never valid: no latch
    self._set_true(pub + 50)
    self.assertTrue(self._tx(self._angle_msg(0, False, False)))
    self.assertFalse(self._tx(self._angle_msg(pub + 50)))   # still the published rule: beyond its limit
    self._set_meas(pub + 50)                            # a valid 0x6A2 latches: the linear limit is wider here
    self.assertTrue(self._tx(self._angle_msg(0, False, False)))
    self.assertTrue(self._tx(self._angle_msg(pub + 50)))

  def test_out_of_sequence_counter_does_not_refresh(self):
    self._start(0, 10.)
    self.safety.set_timer(1_000_000 + 40_000)
    self._rx(self._lin_msg(0, counter=0))
    self._rx(self._lin_msg(0, counter=2))               # skipped one: not a fresh sample
    self.safety.set_timer(1_000_000 + 60_000)
    self.assertFalse(self._tx(self._angle_msg(0)))      # the last in-sequence sample is 60 ms old
    self._rx(self._lin_msg(0, counter=3))
    self.assertTrue(self._tx(self._angle_msg(0, False, False)))
    self.assertTrue(self._tx(self._angle_msg(0)))


class TestHondaNidecPcmAltSafety(TestHondaNidecPcmSafety):
  """
    Covers the Honda Nidec safety mode with alt SCM messages
  """
  DBC = "acura_ilx_2016_can_generated"

  SAFETY_PARAM = HondaSafetyFlags.NIDEC_ALT

  def _acc_state_msg(self, main_on):
    values = {"MAIN_ON": main_on}
    return self.packer.make_can_msg_safety("SCM_BUTTONS", self.PT_BUS, values)

  def _button_msg(self, buttons, main_on=False, bus=None):
    bus = self.PT_BUS if bus is None else bus
    values = {"CRUISE_BUTTONS": buttons, "MAIN_ON": main_on}
    return self.packer.make_can_msg_safety("SCM_BUTTONS", bus, values)


# ********************* Honda Bosch **********************


class TestHondaBoschSafetyBase(HondaBase):
  DBC = "honda_civic_hatchback_ex_2017_can_generated"
  SAFETY_MODEL = CarParams.SafetyModel.hondaBosch

  PT_BUS = 1
  STEER_BUS = 0
  BUTTONS_BUS = 1

  TX_MSGS = [[0xE4, 0], [0xE5, 0], [0x296, 1], [0x33D, 0], [0x33DA, 0], [0x33DB, 0], [0x16F118F0, 0]]
  FWD_BLACKLISTED_ADDRS = {2: [0xE4, 0xE5, 0x33D, 0x33DA, 0x33DB]}
  RELAY_MALFUNCTION_ADDRS = {0: (0xE4, 0xE5, 0x33D, 0x33DA, 0x33DB)}  # STEERING_CONTROL, BOSCH_SUPPLEMENTAL_1

  def test_supplemental_control_payload(self):
    admitted = [0xE5, self.STEER_BUS] in self.TX_MSGS
    payload = bytes.fromhex("0400801000000000")
    for allowed in (False, True):
      self.safety.set_controls_allowed(allowed)
      for checksum in (0, 1, 127, 255):
        data = payload[:7] + bytes([checksum])
        self.assertEqual(admitted, self._tx(libsafety_py.make_CANPacket(0xE5, self.STEER_BUS, data)))
      for bit in range(56):
        data = (int.from_bytes(payload, "little") ^ (1 << bit)).to_bytes(8, "little")
        self.assertFalse(self._tx(libsafety_py.make_CANPacket(0xE5, self.STEER_BUS, data)), (allowed, bit))

  def _alt_brake_msg(self, brake):
    values = {"BRAKE_PRESSED": brake}
    return self.packer.make_can_msg_safety("BRAKE_MODULE", self.PT_BUS, values)

  def _send_brake_msg(self, brake):
    pass

  def test_spam_cancel_safety_check(self):
    self.safety.set_controls_allowed(0)
    self.assertTrue(self._tx(self._button_msg(Btn.CANCEL, bus=self.BUTTONS_BUS)))
    self.assertFalse(self._tx(self._button_msg(Btn.RESUME, bus=self.BUTTONS_BUS)))
    self.assertFalse(self._tx(self._button_msg(Btn.SET, bus=self.BUTTONS_BUS)))
    # do not block resume if we are engaged already
    self.safety.set_controls_allowed(1)
    self.assertTrue(self._tx(self._button_msg(Btn.RESUME, bus=self.BUTTONS_BUS)))


class TestHondaBoschBcanTurnSignalSafetyBase(TestHondaBoschSafetyBase):
  """Bosch with radar: the body BCM's B-CAN turn signal command 0x16F118F0"""

  def _bcan_msg(self, dat, bus=0):
    return libsafety_py.make_CANPacket(0x16F118F0, bus, bytes(dat))

  def test_bcan_turn_signal_start_allowed_when_steering_permitted(self):
    self.safety.set_controls_allowed(1)
    for side in (0x0A, 0x0B):
      self.assertTrue(self._tx(self._bcan_msg([0x30, side, 0x0F, 0, 0, 0, 0, 0])), side)

  def test_bcan_turn_signal_start_blocked_when_not_permitted(self):
    self.safety.set_controls_allowed(0)
    for side in (0x0A, 0x0B):
      self.assertFalse(self._tx(self._bcan_msg([0x30, side, 0x0F, 0, 0, 0, 0, 0])), side)  # valid frame, only lateral differs

  def test_bcan_turn_signal_cancel_allowed_when_not_permitted(self):
    for controls_allowed in (0, 1):
      self.safety.set_controls_allowed(controls_allowed)
      self.assertTrue(self._tx(self._bcan_msg([0x20, 0, 0, 0, 0, 0, 0, 0])), controls_allowed)

  def test_bcan_turn_signal_wrong_data_blocked(self):
    # each frame differs from the accepted start [0x30, 0x0A, 0x0F, 0, 0, 0, 0, 0] (or the all-zero cancel) in one byte
    self.safety.set_controls_allowed(1)
    blocked = [
      [0x20, 0x0A, 0x0F, 0, 0, 0, 0, 0],  # cancel byte0 with a start tail
      [0x21, 0x0A, 0x0F, 0, 0, 0, 0, 0],  # other byte0
      [0x31, 0x0A, 0x0F, 0, 0, 0, 0, 0],
      [0x30, 0x00, 0x0F, 0, 0, 0, 0, 0],  # other byte1
      [0x30, 0x09, 0x0F, 0, 0, 0, 0, 0],
      [0x30, 0x0C, 0x0F, 0, 0, 0, 0, 0],
      [0x30, 0x0A, 0x00, 0, 0, 0, 0, 0],  # byte2 = 0x00
      [0x30, 0x0A, 0x03, 0, 0, 0, 0, 0],  # byte2 = 0x03 (rejected by the BCM: 7F 30 31)
      [0x30, 0x0A, 0x0E, 0, 0, 0, 0, 0],  # byte2 = 0x0E
      [0x30, 0x0A, 0x10, 0, 0, 0, 0, 0],  # byte2 = 0x10
    ]
    for i in range(3, 8):  # nonzero tail, one byte at a time
      blocked.append([0x30, 0x0A, 0x0F] + [1 if j == i else 0 for j in range(3, 8)])
    for i in range(1, 8):  # cancel with one nonzero byte
      blocked.append([0x20] + [1 if j == i else 0 for j in range(1, 8)])
    for dat in blocked:
      self.assertFalse(self._tx(self._bcan_msg(dat)), msg=str(dat))

  def test_bcan_turn_signal_wrong_bus_or_len_blocked(self):
    self.safety.set_controls_allowed(1)
    dat = bytes([0x30, 0x0A, 0x0F, 0, 0, 0, 0, 0])
    self.assertTrue(self._tx(self._bcan_msg(dat)), msg="control: the same frame on bus 0, len 8")
    for bus in (1, 2, 3):
      self.assertFalse(self._tx(self._bcan_msg(dat, bus=bus)), msg=str((bus, dat)))
    self.assertFalse(self._tx(libsafety_py.make_CANPacket(0x16F118F0, 0, dat[:5])), msg="len 5")
    self.assertFalse(self._tx(libsafety_py.make_CANPacket(0x16F118F0, 0, dat + b"\x00\x00\x00\x00")), msg="len 12")


class TestHondaBoschAltBrakeSafetyBase(TestHondaBoschSafetyBase):
  """
    Base Bosch safety test class with an alternate brake message
  """
  SAFETY_PARAM = HondaSafetyFlags.ALT_BRAKE

  def _user_brake_msg(self, brake):
    return self._alt_brake_msg(brake)

  def test_alt_brake_rx_hook(self):
    self.safety.set_honda_alt_brake_msg(1)
    self.safety.set_controls_allowed(1)
    msg = self._alt_brake_msg(0)
    self.assertTrue(self._rx(msg))
    msg[0].data[2] = msg[0].data[2] & 0xF0  # invalidate checksum
    self.assertFalse(self._rx(msg))
    self.assertFalse(self.safety.get_controls_allowed())

  def test_alt_disengage_on_brake(self):
    self.safety.set_honda_alt_brake_msg(1)
    self.safety.set_controls_allowed(1)
    self._rx(self._alt_brake_msg(1))
    self.assertFalse(self.safety.get_controls_allowed())

    self.safety.set_honda_alt_brake_msg(0)
    self.safety.set_controls_allowed(1)
    self._rx(self._alt_brake_msg(1))
    self.assertTrue(self.safety.get_controls_allowed())


class TestHondaBoschSafety(HondaPcmEnableBase, TestHondaBoschBcanTurnSignalSafetyBase):
  """
    Covers the Honda Bosch safety mode with stock longitudinal
  """


class TestHondaBoschAltBrakeSafety(HondaPcmEnableBase, TestHondaBoschAltBrakeSafetyBase, TestHondaBoschBcanTurnSignalSafetyBase):
  """
    Covers the Honda Bosch safety mode with stock longitudinal and an alternate brake message
  """


class TestHondaBoschRdxLinearAngleSafety(_HondaAngleStandardTests, HondaPcmEnableBase, TestHondaBoschAltBrakeSafetyBase):
  """
    RDX 3G (TJB) on the linear-angle EPS build 0x0C: the Clarity 0xE4 angle frame and rules on Bosch. The EPS has no
    0x14A, so 0x6A2 EPS_LINEAR_ANGLE on the powertrain bus is an RX check and the only measured angle, linear from the
    start; the 3.6 m/s^2 angle is the standard vehicle model at the on-center ratio. Every Bosch alt-brake test still runs.
  """
  DBC = "acura_rdx_2020_can_generated"
  PROFILE = ANGLE_PROFILES[HONDA_CAR.ACURA_RDX_3G]
  SAFETY_PARAM = HondaSafetyFlags.ALT_BRAKE | HondaSafetyFlags.MEPS_ANGLE | safety_param_bits(PROFILE)
  ANGLE_MAX_CAN = 5785
  JUMP = TestHondaNidecClarityAngleSafety.JUMP

  def _raw_e4(self, target, b2, byte3=0):
    # built raw: Bosch's STEERING_CONTROL has no signal for the retired payload bit (byte 2 bit 5)
    from opendbc.car.honda.hondacan import honda_checksum
    t = target & 0xFFFF
    dat = bytearray([t >> 8, t & 0xFF, b2, byte3, 0])
    dat[4] = honda_checksum(0xE4, None, dat)
    return libsafety_py.make_CANPacket(0xE4, self.STEER_BUS, bytes(dat))

  def _angle_msg(self, target, request=True, payload=True, byte3=0):
    return self._raw_e4(target, TestHondaNidecClarityAngleSafety._b2(request, payload), byte3)

  def _v3_msg(self, target, b2):
    return self._raw_e4(target, b2)

  def _lin_msg(self, raw, corrupt=False):
    # EPS_LINEAR_ANGLE, built raw (not every platform DBC has it): bytes 0-1 linear, 2-3 published, counter in byte 7
    from opendbc.car.honda.hondacan import honda_checksum
    self._lin_counter = (getattr(self, "_lin_counter", -1) + 1) & 3
    w = raw & 0xFFFF
    dat = bytearray([w >> 8, w & 0xFF, w >> 8, w & 0xFF, 0, 0, 1, self._lin_counter << 4])
    dat[7] |= honda_checksum(0x6A2, None, dat) ^ (0x01 if corrupt else 0)
    return libsafety_py.make_CANPacket(0x6A2, self.PT_BUS, bytes(dat))

  def _set_meas(self, raw, checksum_ok=True):
    for _ in range(6):
      self._rx(self._lin_msg(raw, corrupt=not checksum_ok))

  def _meas_msg(self, raw):
    return self._lin_msg(raw)

  _set_speed = TestHondaNidecClarityAngleSafety._set_speed
  _start = TestHondaNidecClarityAngleSafety._start
  _lim = TestHondaNidecClarityAngleSafety._lim

  def _std(self, v_ms):
    # the vehicle-model 3.6 m/s^2 angle, deg (lateral.h get_angle_from_curvature), capped at 578.4
    return vm_angle_limit(v_ms, self.PROFILE)

  def _step(self, v_ms):
    s = max(v_ms - 1., 1.)
    return int(min(self._std(s) * 10 / 100., float(np.interp(s, *self.JUMP))) + 1)

  test_angle_frames_need_lateral = TestHondaNidecClarityAngleSafety.test_angle_frames_need_lateral
  test_inactive_frame_is_standby_or_zero = TestHondaNidecClarityAngleSafety.test_inactive_frame_is_standby_or_zero
  test_first_target_within_one_step_of_the_wheel = TestHondaNidecClarityAngleSafety.test_first_target_within_one_step_of_the_wheel
  test_step_limit_by_speed = TestHondaNidecClarityAngleSafety.test_step_limit_by_speed
  test_lateral_accel_limit = TestHondaNidecClarityAngleSafety.test_lateral_accel_limit
  test_held_target_as_the_limit_shrinks = TestHondaNidecClarityAngleSafety.test_held_target_as_the_limit_shrinks
  test_drift_never_passes_the_limit = TestHondaNidecClarityAngleSafety.test_drift_never_passes_the_limit
  test_stale_or_invalid_measured_angle = TestHondaNidecClarityAngleSafety.test_stale_or_invalid_measured_angle
  test_first_target_window_is_the_recent_wheel_samples = TestHondaNidecClarityAngleSafety.test_first_target_window_is_the_recent_wheel_samples
  test_no_measured_angle_after_init = TestHondaNidecClarityAngleSafety.test_no_measured_angle_after_init

  def test_protocol_v2_frames_are_blocked(self):
    # protocol v2 (request + payload bit, byte 3 MODE / AUTH) is retired: never allowed, even at the wheel with lateral on
    for b3 in (0x01, 0x81, 0xF1, 0x00):
      self._start(0, 21.)
      self.assertFalse(self._tx(self._raw_e4(0, 0xA0, b3)), hex(b3))
      self.assertFalse(self._tx(self._raw_e4(0, 0x80, b3)), hex(b3))
      self.assertEqual(self._tx(self._raw_e4(0, 0x00, b3)), b3 == 0, hex(b3))

  def test_limit_numbers(self):
    # row 1 (CR-V 5G measured model, shared with the RDX and Insight): 29.2 deg at 20 m/s, 16.9 at 30, 96.0 at 10; capped at 578.4
    self.assertEqual(self._lim(21.), 293)
    self.assertEqual(self._lim(31.), 169)
    self.assertEqual(self._lim(11.), 961)
    self.assertEqual(self._lim(2.), 5785)

  def test_jerk_step_is_the_standard_rate(self):
    self.assertEqual(self._step(21.), 3)   # row 1: the 29.2 deg 3.6 m/s^2 angle per second at panda speed 20, 0.29 deg/frame
    self.assertEqual(self._step(3.), 41)

  def test_other_angle_messages_do_not_feed(self):
    # neither the column sensor 0x156 nor a 0x14A (which this EPS never sends) stands in for 0x6A2
    from opendbc.car.honda.hondacan import honda_checksum
    dat = bytearray(8)
    dat[7] = honda_checksum(0x14A, None, dat)
    for msg in (self.packer.make_can_msg_safety("STEERING_SENSORS", self.PT_BUS, {"STEER_ANGLE": -10.}),
                libsafety_py.make_CANPacket(0x14A, self.PT_BUS, bytes(dat))):
      self._start(0, 10.)
      self.safety.set_timer(1_000_000 + 50_001)
      for _ in range(6):
        self._rx(msg)
      self.assertFalse(self._tx(self._angle_msg(0)))

  def test_profile_without_a_row_never_steers(self):
    # Bosch angle mode is always a profile: profile 0 has no row there, nor do the unallocated 10..15 (rows 1..9 exist)
    for profile in (0, 10, 15):
      param = HondaSafetyFlags.ALT_BRAKE | HondaSafetyFlags.MEPS_ANGLE | ((profile & 7) << ANGLE_PROFILE_SHIFT) | (256 if profile & 8 else 0)
      self.safety.set_safety_hooks(self.SAFETY_MODEL, param)
      self._start(0, 10.)
      self.assertFalse(self._tx(self._angle_msg(0)), profile)
      self.assertTrue(self._tx(self._angle_msg(0, False, False)), profile)

  def test_angle_bit_needs_the_linear_angle(self):
    # with the angle bit, 0x6A2 is an RX check: a bad checksum fails it
    self.assertTrue(self._rx(self._lin_msg(0)))
    self.assertFalse(self._rx(self._lin_msg(0, corrupt=True)))


class TestHondaNidecProfileAngleSafety(_HondaAngleStandardTests, TestHondaNidecPcmSafety):
  """
    A Nidec platform on a linear-angle profile: the same rule as the Bosch RDX row (0x6A2 the RX check, the vehicle
    model), on the Nidec hooks. Uses the RDX row as the example profile. Every Nidec PCM test still runs.
  """
  PROFILE = ANGLE_PROFILES[HONDA_CAR.ACURA_RDX_3G]
  SAFETY_PARAM = HondaSafetyFlags.MEPS_ANGLE | safety_param_bits(PROFILE)
  ANGLE_MAX_CAN = 5785
  JUMP = TestHondaNidecClarityAngleSafety.JUMP
  _angle_msg = TestHondaBoschRdxLinearAngleSafety._angle_msg
  _raw_e4 = TestHondaBoschRdxLinearAngleSafety._raw_e4
  _v3_msg = TestHondaBoschRdxLinearAngleSafety._v3_msg
  _lin_msg = TestHondaBoschRdxLinearAngleSafety._lin_msg
  _set_meas = TestHondaBoschRdxLinearAngleSafety._set_meas
  _meas_msg = TestHondaBoschRdxLinearAngleSafety._meas_msg
  _set_speed = TestHondaBoschRdxLinearAngleSafety._set_speed
  _start = TestHondaBoschRdxLinearAngleSafety._start
  _lim = TestHondaBoschRdxLinearAngleSafety._lim
  _std = TestHondaBoschRdxLinearAngleSafety._std
  _step = TestHondaBoschRdxLinearAngleSafety._step
  test_angle_frames_need_lateral = TestHondaBoschRdxLinearAngleSafety.test_angle_frames_need_lateral
  test_inactive_frame_is_standby_or_zero = TestHondaBoschRdxLinearAngleSafety.test_inactive_frame_is_standby_or_zero
  test_first_target_within_one_step_of_the_wheel = TestHondaBoschRdxLinearAngleSafety.test_first_target_within_one_step_of_the_wheel
  test_step_limit_by_speed = TestHondaBoschRdxLinearAngleSafety.test_step_limit_by_speed
  test_lateral_accel_limit = TestHondaBoschRdxLinearAngleSafety.test_lateral_accel_limit
  test_drift_never_passes_the_limit = TestHondaBoschRdxLinearAngleSafety.test_drift_never_passes_the_limit
  test_stale_or_invalid_measured_angle = TestHondaBoschRdxLinearAngleSafety.test_stale_or_invalid_measured_angle
  test_no_measured_angle_after_init = TestHondaBoschRdxLinearAngleSafety.test_no_measured_angle_after_init
  test_limit_numbers = TestHondaBoschRdxLinearAngleSafety.test_limit_numbers
  test_other_angle_messages_do_not_feed = TestHondaBoschRdxLinearAngleSafety.test_other_angle_messages_do_not_feed
  test_angle_bit_needs_the_linear_angle = TestHondaBoschRdxLinearAngleSafety.test_angle_bit_needs_the_linear_angle


class TestHondaNidecCivicLinearAngleSafety(TestHondaNidecProfileAngleSafety):
  """
    Civic (Nidec, 2016-18: TBA-A030, TEG-A010) on the SH-2A linear-angle EPS build 0x0C, its own row 2 (on-center ratio
    14.99 from paramsd on 16 TEG routes). Every Nidec PCM test still runs.
  """
  DBC = "honda_civic_touring_2016_can_generated"
  PROFILE = ANGLE_PROFILES[HONDA_CAR.HONDA_CIVIC]
  SAFETY_PARAM = HondaSafetyFlags.MEPS_ANGLE | safety_param_bits(PROFILE)

  def test_limit_numbers(self):
    # row 2 (measured understeer, 11-23): 24.5 deg at 20 m/s, 12.9 at 30, 86.9 at 10; capped at 578.4 deg
    self.assertEqual(self.PROFILE.index, 2)
    self.assertEqual(self._lim(21.), 246)
    self.assertEqual(self._lim(31.), 130)
    self.assertEqual(self._lim(11.), 870)
    self.assertEqual(self._lim(2.), 5785)


class _HondaBoschSh2aLinearAngleBase(_HondaAngleStandardTests, HondaPcmEnableBase, TestHondaBoschSafetyBase):
  """The RDX row's rules (TestHondaBoschRdxLinearAngleSafety) on the standard Bosch hooks (no alt brake)."""
  ANGLE_MAX_CAN = 5785
  JUMP = TestHondaNidecClarityAngleSafety.JUMP
  LIMITS = ()   # (speed m/s, panda limit 0.1 deg) for the row
  for _n in ("_angle_msg", "_raw_e4", "_v3_msg", "_lin_msg", "_set_meas", "_meas_msg", "_set_speed", "_start", "_lim", "_std", "_step",
             "test_angle_frames_need_lateral", "test_inactive_frame_is_standby_or_zero", "test_first_target_within_one_step_of_the_wheel",
             "test_step_limit_by_speed", "test_lateral_accel_limit", "test_held_target_as_the_limit_shrinks",
             "test_drift_never_passes_the_limit", "test_stale_or_invalid_measured_angle",
             "test_first_target_window_is_the_recent_wheel_samples", "test_no_measured_angle_after_init",
             "test_protocol_v2_frames_are_blocked", "test_other_angle_messages_do_not_feed", "test_angle_bit_needs_the_linear_angle"):
    locals()[_n] = getattr(TestHondaBoschRdxLinearAngleSafety, _n)
  del _n

  def test_limit_numbers(self):
    for v, lim in self.LIMITS:
      self.assertEqual(self._lim(v), lim, v)
    self.assertEqual(self._lim(2.), 5785)

  def test_profile_without_a_row_never_steers(self):
    # Bosch angle mode is always a profile: profile 0 has no row there, nor do the unallocated 10..15 (rows 1..9 exist)
    for profile in (0, 10, 15):
      self.safety.set_safety_hooks(self.SAFETY_MODEL, HondaSafetyFlags.MEPS_ANGLE | ((profile & 7) << ANGLE_PROFILE_SHIFT) | (256 if profile & 8 else 0))
      self._start(0, 10.)
      self.assertFalse(self._tx(self._angle_msg(0)), profile)
      self.assertTrue(self._tx(self._angle_msg(0, False, False)), profile)


class TestHondaBoschCivicLinearAngleSafety(_HondaBoschSh2aLinearAngleBase):
  """Civic Bosch (TGG-A120, TBA-C020, TBA-C120) on build 0x0C/0x0D, row 3 (its own measured model: 16.0 paramsd, K_us 0.00068 - 1 sigma)."""
  PROFILE = ANGLE_PROFILES[HONDA_CAR.HONDA_CIVIC_BOSCH]
  SAFETY_PARAM = HondaSafetyFlags.MEPS_ANGLE | safety_param_bits(PROFILE)
  LIMITS = ((21., 279), (31., 156), (11., 945))


class TestHondaBoschCrv5gLinearAngleSafety(_HondaBoschSh2aLinearAngleBase):
  """CR-V 5G (TLA-A040, TLA-A220) on build 0x0C/0x0D, row 1 (its own measured model, shared by the RDX and the Insight)."""
  PROFILE = ANGLE_PROFILES[HONDA_CAR.HONDA_CRV_5G]
  SAFETY_PARAM = HondaSafetyFlags.MEPS_ANGLE | safety_param_bits(PROFILE)
  LIMITS = ((21., 293), (31., 169), (11., 961))


class TestHondaBoschInsightLinearAngleSafety(_HondaBoschSh2aLinearAngleBase):
  """Insight (TXM-A040) on build 0x0C/0x0D, row 1 (the CR-V's measured model; the Insight's own 17.66/-0.00074 is 0.91-1.00 of it)."""
  DBC = "honda_insight_ex_2019_can_generated"
  PROFILE = ANGLE_PROFILES[HONDA_CAR.HONDA_INSIGHT]
  SAFETY_PARAM = HondaSafetyFlags.MEPS_ANGLE | safety_param_bits(PROFILE)
  LIMITS = ((21., 293), (31., 169), (11., 961))


class TestHondaBoschAccordLinearAngleSafety(_HondaAngleStandardTests, HondaPcmEnableBase, TestHondaBoschAltBrakeSafetyBase,
                                            TestHondaBoschBcanTurnSignalSafetyBase):
  """
    Accord 10G (TVA-A160) on the TVA angle build 0x15 (39990+TVA+A160), row 8 (its own 16.40 / 2.83 / -0.0008 model, the EPS's
    clamp model; the first row past bits 15:13, profile bit 3 in param bit 8). The real Accord word: ALT_BRAKE (0x1BE on the
    powertrain bus), stock longitudinal, the angle bit and profile 8 = 4353 (test_accord_angle_mode.py builds it from the car's
    fingerprint).
    Every EPS frame is on the Bosch powertrain bus (comma bus 1), so 0x6A2 is the RX check there. Every Bosch alt-brake test
    still runs.
  """
  DBC = "honda_civic_hatchback_ex_2017_can_generated"
  PROFILE = ANGLE_PROFILES[HONDA_CAR.HONDA_ACCORD]
  SAFETY_PARAM = HondaSafetyFlags.ALT_BRAKE | HondaSafetyFlags.MEPS_ANGLE | safety_param_bits(PROFILE)
  ANGLE_MAX_CAN = 5785
  JUMP = TestHondaNidecClarityAngleSafety.JUMP
  for _n in ("_angle_msg", "_raw_e4", "_v3_msg", "_lin_msg", "_set_meas", "_meas_msg", "_set_speed", "_start", "_lim", "_std", "_step",
             "test_angle_frames_need_lateral", "test_inactive_frame_is_standby_or_zero", "test_first_target_within_one_step_of_the_wheel",
             "test_step_limit_by_speed", "test_lateral_accel_limit", "test_held_target_as_the_limit_shrinks",
             "test_drift_never_passes_the_limit", "test_stale_or_invalid_measured_angle",
             "test_first_target_window_is_the_recent_wheel_samples", "test_no_measured_angle_after_init",
             "test_protocol_v2_frames_are_blocked", "test_other_angle_messages_do_not_feed", "test_angle_bit_needs_the_linear_angle",
             "test_profile_without_a_row_never_steers"):
    locals()[_n] = getattr(TestHondaBoschRdxLinearAngleSafety, _n)
  del _n

  def test_real_accord_word(self):
    self.assertEqual(self.PROFILE.index, 8)
    self.assertEqual(int(self.SAFETY_PARAM), 4353)
    self.assertEqual(int(self.SAFETY_PARAM) & 0xE000, 0)   # profile bits 2:0 are 0, bit 3 is param bit 8

  def test_limit_numbers(self):
    # row 8 (the Accord's own model): 31.5 deg at 20 m/s, 18.2 at 30, 103.1 at 10; capped at 578.4
    self.assertEqual(self._lim(21.), 315)
    self.assertEqual(self._lim(31.), 183)
    self.assertEqual(self._lim(11.), 1031)
    self.assertEqual(self._lim(2.), 5785)

  def test_jerk_step_is_the_standard_rate(self):
    self.assertEqual(self._step(21.), 4)   # row 8: the 31.5 deg 3.6 m/s^2 angle per second at panda speed 20, 0.31 deg/frame
    self.assertEqual(self._step(3.), 41)

  def test_row_8_needs_param_bit_8(self):
    # without bit 8 the same word is profile 0 on Bosch (no row): it never steers
    self.safety.set_safety_hooks(self.SAFETY_MODEL, int(self.SAFETY_PARAM) & ~256)
    self._start(0, 10.)
    self.assertFalse(self._tx(self._angle_msg(0)))
    self.assertTrue(self._tx(self._angle_msg(0, False, False)))

  def test_linear_angle_on_bus_0_does_not_feed(self):
    # the EPS's bus is the powertrain bus (1): a 0x6A2 on bus 0 is neither the RX check nor a measured angle
    self.assertEqual(self.PT_BUS, 1)
    self._start(0, 10.)
    self.safety.set_timer(1_000_000 + 50_001)
    for _ in range(6):
      msg = self._lin_msg(0)
      msg[0].bus = 0
      self._rx(msg)
    self.assertFalse(self._tx(self._angle_msg(0)))
    self._set_meas(0)
    self.assertTrue(self._tx(self._angle_msg(0)))


class TestHondaBoschAccordLongLinearAngle(unittest.TestCase):
  """
    The same Accord with openpilot longitudinal (alpha): the word gets BOSCH_LONG (4355) and 0xE4 goes to the powertrain bus
    (radar disabled). The angle rule is the same; the Bosch longitudinal tests run in TestHondaBoschLongSafety.
  """
  PROFILE = ANGLE_PROFILES[HONDA_CAR.HONDA_ACCORD]
  SAFETY_PARAM = HondaSafetyFlags.ALT_BRAKE | HondaSafetyFlags.BOSCH_LONG | HondaSafetyFlags.MEPS_ANGLE | safety_param_bits(PROFILE)
  PT_BUS = 1

  def setUp(self):
    self.safety = libsafety_py.libsafety
    self.safety.set_safety_hooks(CarParams.SafetyModel.hondaBosch, int(self.SAFETY_PARAM))
    self.safety.init_tests()
    self.packer = common.CANPackerSafety("honda_civic_hatchback_ex_2017_can_generated")

  def _e4(self, target, b2, bus):
    from opendbc.car.honda.hondacan import honda_checksum
    t = target & 0xFFFF
    dat = bytearray([t >> 8, t & 0xFF, b2, 0, 0])
    dat[4] = honda_checksum(0xE4, None, dat)
    return libsafety_py.make_CANPacket(0xE4, bus, bytes(dat))

  def _lin(self, raw, counter, bus):
    from opendbc.car.honda.hondacan import honda_checksum
    w = raw & 0xFFFF
    dat = bytearray([w >> 8, w & 0xFF, w >> 8, w & 0xFF, 0, 0, 1, (counter & 3) << 4])
    dat[7] |= honda_checksum(0x6A2, None, dat)
    return libsafety_py.make_CANPacket(0x6A2, bus, bytes(dat))

  def _start(self, lin_bus):
    self.safety.set_timer(1_000_000)
    for i in range(6):
      self.safety.safety_rx_hook(self.packer.make_can_msg_safety("ENGINE_DATA", self.PT_BUS, {"XMISSION_SPEED": 36.}))
      self.safety.safety_rx_hook(self._lin(-50, i, lin_bus))
    self.safety.set_controls_allowed(True)

  def test_real_accord_word(self):
    self.assertEqual(self.PROFILE.index, 8)
    self.assertEqual(int(self.SAFETY_PARAM), 4355)

  def test_angle_frames_on_the_powertrain_bus(self):
    self._start(self.PT_BUS)
    self.assertTrue(self.safety.safety_tx_hook(self._e4(-50, 0x4C, 1)))     # DRIVE at the wheel, on bus 1
    self.assertFalse(self.safety.safety_tx_hook(self._e4(-50, 0x4C, 0)))    # never on the radar bus with the radar disabled
    self.assertTrue(self.safety.safety_tx_hook(self._e4(0, 0x0D, 1)))       # STANDBY
    self.assertFalse(self.safety.safety_tx_hook(self._e4(-50 + 200, 0x4C, 1)))   # a 20 deg jump

  def test_linear_angle_only_from_the_powertrain_bus(self):
    self._start(0)
    self.assertFalse(self.safety.safety_tx_hook(self._e4(-50, 0x4C, 1)))


class TestHondaNidecFitAngleSafety(_HondaAngleStandardTests, TestHondaNidecPcmAltSafety):
  """
    Fit (T5R-C030) on angle-profile row 7 (PROVISIONAL: its CarSpecs model, no Fit routes): the profile rule (0x6A2 the RX
    check, the vehicle model) on the Nidec hooks with alt SCM messages. Every Nidec alt PCM test still runs.
  """
  PROFILE = ANGLE_PROFILES[HONDA_CAR.HONDA_FIT]
  SAFETY_PARAM = HondaSafetyFlags.NIDEC_ALT | HondaSafetyFlags.MEPS_ANGLE | safety_param_bits(PROFILE)
  ANGLE_MAX_CAN = 5785
  JUMP = TestHondaNidecClarityAngleSafety.JUMP
  _angle_msg = TestHondaBoschRdxLinearAngleSafety._angle_msg
  _raw_e4 = TestHondaBoschRdxLinearAngleSafety._raw_e4
  _v3_msg = TestHondaBoschRdxLinearAngleSafety._v3_msg
  _lin_msg = TestHondaBoschRdxLinearAngleSafety._lin_msg
  _set_meas = TestHondaBoschRdxLinearAngleSafety._set_meas
  _meas_msg = TestHondaBoschRdxLinearAngleSafety._meas_msg
  _set_speed = TestHondaBoschRdxLinearAngleSafety._set_speed
  _start = TestHondaBoschRdxLinearAngleSafety._start
  _lim = TestHondaBoschRdxLinearAngleSafety._lim
  _std = TestHondaBoschRdxLinearAngleSafety._std
  _step = TestHondaBoschRdxLinearAngleSafety._step
  test_angle_frames_need_lateral = TestHondaBoschRdxLinearAngleSafety.test_angle_frames_need_lateral
  test_inactive_frame_is_standby_or_zero = TestHondaBoschRdxLinearAngleSafety.test_inactive_frame_is_standby_or_zero
  test_first_target_within_one_step_of_the_wheel = TestHondaBoschRdxLinearAngleSafety.test_first_target_within_one_step_of_the_wheel
  test_step_limit_by_speed = TestHondaBoschRdxLinearAngleSafety.test_step_limit_by_speed
  test_lateral_accel_limit = TestHondaBoschRdxLinearAngleSafety.test_lateral_accel_limit
  test_drift_never_passes_the_limit = TestHondaBoschRdxLinearAngleSafety.test_drift_never_passes_the_limit
  test_stale_or_invalid_measured_angle = TestHondaBoschRdxLinearAngleSafety.test_stale_or_invalid_measured_angle
  test_no_measured_angle_after_init = TestHondaBoschRdxLinearAngleSafety.test_no_measured_angle_after_init
  test_other_angle_messages_do_not_feed = TestHondaBoschRdxLinearAngleSafety.test_other_angle_messages_do_not_feed
  test_angle_bit_needs_the_linear_angle = TestHondaBoschRdxLinearAngleSafety.test_angle_bit_needs_the_linear_angle

  def test_limit_numbers(self):
    # row 7 = the Fit's own model: 3.6 m/s^2 angle at speed - 1 m/s, 0.1 deg, +1 (panda's rounding), capped at 578.4 deg
    for v in (6., 11., 21., 31., 41.):
      self.assertEqual(self._lim(v), int(vm_angle_limit(v - 1., self.PROFILE) * 10 + 1), v)
    self.assertEqual(self._lim(2.), 5785)


class TestHondaNidecAccord9gAngleSafety(TestHondaNidecFitAngleSafety):
  """
    Accord 9G (T2F EPS, build 0x15) on its own profile 9: the profile rule on the Nidec alt-SCM hooks, plus 0xE4 byte 3 as
    the EPS V13-BOOST selector (fork interface spec 2026-12-13): on a DRIVE frame while lateral is allowed only 0x00,
    0xB0-0xBB (telemetry mode select; 0xBA / 0xBB = EPS V15-CHOPSRC modes 10 / 11), 0xC0 (boost off) and 0xC1 (Lever A);
    0xC2 / 0xC3 (Lever B) stay blocked (HONDA_BOOST_LEVER_B_ALLOWED 0); 0xA0-0xA7 (raw multiplier), 0xBC-0xBF, 0xC4-0xCF and
    everything else blocked. STANDBY (lateral allowed or not): 0x00 or a telemetry select 0xB0-0xBB. No DRIVE
    frame without lateral. Every other profile keeps byte 3 == 0.
  """
  PROFILE = ANGLE_PROFILES[HONDA_CAR.HONDA_ACCORD_9G]
  SAFETY_PARAM = HondaSafetyFlags.NIDEC_ALT | HondaSafetyFlags.MEPS_ANGLE | safety_param_bits(PROFILE)
  DRIVE_OK = frozenset({0x00, 0xC0, 0xC1} | {0xB0 | m for m in range(12)})
  STANDBY_OK = frozenset({0x00} | {0xB0 | m for m in range(12)})

  def test_profile_is_9(self):
    self.assertEqual(self.PROFILE.index, 9)

  def test_whitelist_on_drive_frames_with_lateral(self):
    for b3 in sorted(self.DRIVE_OK):
      self._start(0, 10.)
      self.assertTrue(self._tx(self._raw_e4(0, 0x4C, b3)), hex(b3))
      self.assertTrue(self._tx(self._raw_e4(self._step(10.) - 1, 0x4C, b3)), hex(b3))

  def test_v15_mode_10_11_alternation_on_engaged_frames(self):
    """Mat's handoff 2026-12-15 (telemetry modes 10/11 alternation): an engaged DRIVE stream that walks its target and
    carries 0xBA / 0xBB every 25th frame (0x00 otherwise) is never blocked: no TX block on 0xE4 with byte 3 = 0xBB (or
    0xBA) while steering, with the target moving on the select frames too. 0xC1 is not part of it."""
    self._start(0, 10.)
    target, sent = 0, []
    for i in range(400):
      target += 1 if (i // 100) % 2 == 0 else -1     # 0.1 deg per frame, out to 10 deg and back
      b3 = (0xBA if (i // 25) % 2 == 0 else 0xBB) if i % 25 == 0 else 0x00
      _advance(self)                                   # 100 Hz, as the car sends them
      self._set_meas(target)
      self.assertTrue(self._tx(self._raw_e4(target, 0x4C, b3)), (i, target, hex(b3)))
      sent.append(b3)
    self.assertEqual(sent.count(0xBB), 8)
    self.assertEqual(sent.count(0xBA), 8)
    self.assertNotIn(0xC1, sent)

  def test_raw_multiplier_always_blocked(self):
    """0xA0-0xA7 bypasses every boost interlock in the firmware: never, DRIVE or STANDBY, lateral or not."""
    for allowed in (True, False):
      for b2 in (0x4C, 0x0D):
        for b3 in range(0xA0, 0xA8):
          self._start(0, 10.)
          self.safety.set_controls_allowed(allowed)
          self.assertFalse(self._tx(self._raw_e4(0, b2, b3)), (allowed, hex(b2), hex(b3)))

  def test_lever_b_blocked(self):
    """0xC2 / 0xC3 (Lever B x2, A+B) are not cleared: the compile-time path HONDA_BOOST_LEVER_B_ALLOWED stays off."""
    for b3 in (0xC2, 0xC3):
      self._start(0, 10.)
      self.assertFalse(self._tx(self._raw_e4(0, 0x4C, b3)), hex(b3))

  def test_reserved_selectors_blocked(self):
    """0xBC-0xBF (no such mode) and 0xC4-0xCF (the firmware masks d3 & 3: 0xC5 = Lever A, 0xC7 = both) are blocked."""
    for b3 in list(range(0xBC, 0xC0)) + list(range(0xC4, 0xD0)):
      self._start(0, 10.)
      self.assertFalse(self._tx(self._raw_e4(0, 0x4C, b3)), hex(b3))

  def test_malformed_byte3_blocked_on_drive(self):
    for b3 in (0x01, 0x07, 0x20, 0x80, 0xA8, 0xAF, 0x90, 0x97, 0xD0, 0xE0, 0xE3, 0xF1, 0xFF, 0x60):
      self._start(0, 10.)
      self.assertFalse(self._tx(self._raw_e4(0, 0x4C, b3)), hex(b3))

  def test_standby_takes_only_zero_or_a_telemetry_select(self):
    """STANDBY, lateral allowed or not: 0x00 and 0xB0-0xBB (mode select) pass; the multiplier, every boost byte and the
    rest stay blocked."""
    for allowed in (False, True):
      self._start(0, 10.)
      self.safety.set_controls_allowed(allowed)
      self.assertTrue(self._tx(self._raw_e4(0, 0x0D, 0x00)), allowed)
      for b3 in [0xB0 | m for m in range(12)]:
        self.assertTrue(self._tx(self._raw_e4(0, 0x0D, b3)), (allowed, hex(b3)))
      for b3 in [0xA0 | c for c in range(8)] + [0xC0 | lv for lv in range(16)] + [0x01, 0xA8, 0xBC, 0xBF, 0xF1]:
        self.assertFalse(self._tx(self._raw_e4(0, 0x0D, b3)), (allowed, hex(b3)))

  def test_standby_select_needs_a_true_standby_frame(self):
    """A select rides only on 0x0D with a zero target: a non-zero target, another marker or a torque-style byte 2 still
    blocks it (and 0x00 there behaves as before)."""
    self.safety.set_controls_allowed(False)
    for b2, target in ((0x0D, 10), (0x0C, 0), (0x4D, 0), (0x8D, 0), (0x00, 0)):
      self._start(0, 10.)
      self.safety.set_controls_allowed(False)
      self.assertFalse(self._tx(self._raw_e4(target, b2, 0xB8)), (hex(b2), target))

  def test_only_zero_without_lateral_or_on_standby(self):
    for allowed in (False, True):
      self._start(0, 10.)
      self.safety.set_controls_allowed(allowed)
      self.assertTrue(self._tx(self._raw_e4(0, 0x0D, 0x00)), allowed)
      for b3 in [0xA0 | c for c in range(8)] + [0xC0 | lv for lv in range(4)] + [0x01, 0xA8, 0xBC, 0xF1]:
        self.assertFalse(self._tx(self._raw_e4(0, 0x0D, b3)), (allowed, hex(b3)))
    self.safety.set_controls_allowed(False)
    for b3 in (0x00, 0xA0, 0xA3, 0xA7, 0xB0, 0xB1, 0xB7, 0xB8, 0xB9, 0xBA, 0xBB, 0xC0, 0xC1, 0xC3):
      self.assertFalse(self._tx(self._raw_e4(0, 0x4C, b3)), hex(b3))         # no DRIVE frame at all without lateral

  def test_byte3_allow_list_exhaustive(self):
    """All 256 byte-3 values: DRIVE with lateral takes exactly {0x00, 0xB0-0xBB, 0xC0, 0xC1}; STANDBY exactly {0x00,
    0xB0-0xBB}, lateral allowed or not; no DRIVE frame passes without lateral."""
    for b3 in range(256):
      self._start(0, 10.)
      self.assertEqual(self._tx(self._raw_e4(0, 0x4C, b3)), b3 in self.DRIVE_OK, hex(b3))
      self._start(0, 10.)
      self.assertEqual(self._tx(self._raw_e4(0, 0x0D, b3)), b3 in self.STANDBY_OK, hex(b3))
      self._start(0, 10.)
      self.safety.set_controls_allowed(False)
      self.assertEqual(self._tx(self._raw_e4(0, 0x0D, b3)), b3 in self.STANDBY_OK, hex(b3))
      self.assertFalse(self._tx(self._raw_e4(0, 0x4C, b3)), hex(b3))

  def test_selector_does_not_relax_the_angle_rule(self):
    for b3 in (0xB1, 0xB8, 0xB9, 0xBA, 0xBB, 0xC0, 0xC1):
      self._start(0, 20.)
      step = self._step(20.)
      self.assertTrue(self._tx(self._raw_e4(0, 0x4C, b3)), hex(b3))
      self.assertFalse(self._tx(self._raw_e4(3 * step + 1, 0x4C, b3)), hex(b3))   # over one jerk step, selector or not
      self.assertFalse(self._tx(self._raw_e4(self._lim(20.) + 10, 0x4C, b3)), hex(b3))

  def test_other_profiles_keep_byte3_zero(self):
    for profile in (ANGLE_PROFILES[HONDA_CAR.HONDA_FIT], ANGLE_PROFILES[HONDA_CAR.ACURA_RDX_3G]):
      self.safety.set_safety_hooks(self.SAFETY_MODEL, HondaSafetyFlags.NIDEC_ALT | HondaSafetyFlags.MEPS_ANGLE |
                                   safety_param_bits(profile))
      for b3 in (0xA0, 0xA3, 0xB0, 0xB1, 0xB9, 0xBA, 0xBB, 0xC0, 0xC3):
        self._start(0, 10.)
        self.assertFalse(self._tx(self._raw_e4(0, 0x4C, b3)), (profile.index, hex(b3)))
        self.assertFalse(self._tx(self._raw_e4(0, 0x0D, b3)), (profile.index, hex(b3)))
      self._start(0, 10.)
      self.assertTrue(self._tx(self._raw_e4(0, 0x4C, 0x00)), profile.index)


class TestHondaNidecRidgelineAngleSafety(TestHondaNidecProfileAngleSafety):
  """
    Profile 5 (HONDA_RIDGELINE, V850 T6Z-A110 angle build 0x0C): the profile rule on the Nidec hooks with the Ridgeline row
  """
  PROFILE = ANGLE_PROFILES[HONDA_CAR.HONDA_RIDGELINE]
  SAFETY_PARAM = HondaSafetyFlags.MEPS_ANGLE | safety_param_bits(PROFILE)
  LIMITS = {21.: 383, 31.: 220, 11.: 1266, 2.: 5785}

  def test_limit_numbers(self):
    # row 5 (measured: SR 18.01, wheelbase 3.18, slip -0.00075; 3.0 + g x roll = 3.59 m/s^2): 38.3 deg at 20 m/s, 21.9 at 30, 126.6 at 10; capped at 578.4 deg
    self.assertEqual(self.PROFILE, ANGLE_PROFILES[HONDA_CAR.HONDA_RIDGELINE])
    for v, lim in self.LIMITS.items():
      self.assertEqual(self._lim(v), lim, v)
      self.assertAlmostEqual(self._lim(v) / 10., min(self._std(v - 1.), 578.4), delta=0.15)


class TestHondaNidecPilotAngleSafety(TestHondaNidecRidgelineAngleSafety):
  """
    Profile 6 (HONDA_PILOT, V850 TG7-A070 angle build 0x0C; measured geometry from one public route)
  """
  PROFILE = ANGLE_PROFILES[HONDA_CAR.HONDA_PILOT]
  SAFETY_PARAM = HondaSafetyFlags.MEPS_ANGLE | safety_param_bits(PROFILE)
  LIMITS = {21.: 388, 31.: 248, 11.: 1148, 2.: 5785}

  def test_limit_numbers(self):
    # row 6 (measured: SR 17.47, wheelbase 2.82, slip -0.001329; 3.59 m/s^2): 38.8 deg at 20 m/s, 24.7 at 30, 114.8 at 10; capped at 578.4 deg
    self.assertEqual(self.PROFILE, ANGLE_PROFILES[HONDA_CAR.HONDA_PILOT])
    for v, lim in self.LIMITS.items():
      self.assertEqual(self._lim(v), lim, v)
      self.assertAlmostEqual(self._lim(v) / 10., min(self._std(v - 1.), 578.4), delta=0.15)


class TestHondaBoschLongSafety(HondaButtonEnableBase, TestHondaBoschBcanTurnSignalSafetyBase):
  """
    Covers the Honda Bosch safety mode with longitudinal control
  """
  SAFETY_PARAM = HondaSafetyFlags.BOSCH_LONG

  NO_GAS = -30000
  MAX_GAS = 2000
  MAX_ACCEL = 3.5  # accel is used for brakes, but openpilot can set positive values
  MIN_ACCEL = -3.5

  STEER_BUS = 1
  TX_MSGS = [[0xE4, 1], [0x1DF, 1], [0x1EF, 1], [0x1FA, 1], [0x30C, 1], [0x33D, 1], [0x33DA, 1], [0x33DB, 1], [0x39F, 1], [0x18DAB0F1, 1], [0x16F118F0, 0]]
  FWD_BLACKLISTED_ADDRS = {}
  # 0x1DF is to test that radar is disabled
  RELAY_MALFUNCTION_ADDRS = {1: (0xE4, 0x1DF, 0x33D, 0x33DA, 0x33DB)}  # STEERING_CONTROL, ACC_CONTROL

  def _send_gas_brake_msg(self, gas, accel):
    values = {
      "GAS_COMMAND": gas,
      "ACCEL_COMMAND": accel,
      "BRAKE_REQUEST": accel < 0,
    }
    return self.packer.make_can_msg_safety("ACC_CONTROL", self.PT_BUS, values)

  # Longitudinal doesn't need to send buttons
  def test_spam_cancel_safety_check(self):
    pass

  def test_diagnostics(self):
    tester_present = libsafety_py.make_CANPacket(0x18DAB0F1, self.PT_BUS, b"\x02\x3E\x80\x00\x00\x00\x00\x00")
    self.assertTrue(self._tx(tester_present))

    not_tester_present = libsafety_py.make_CANPacket(0x18DAB0F1, self.PT_BUS, b"\x03\xAA\xAA\x00\x00\x00\x00\x00")
    self.assertFalse(self._tx(not_tester_present))

  def test_gas_safety_check(self):
    for controls_allowed in [True, False]:
      for gas in np.arange(self.NO_GAS, self.MAX_GAS + 2000, 100):
        accel = 0 if gas < 0 else gas / 1000
        self.safety.set_controls_allowed(controls_allowed)
        send = (controls_allowed and 0 <= gas <= self.MAX_GAS) or gas == self.NO_GAS
        self.assertEqual(send, self._tx(self._send_gas_brake_msg(gas, accel)), (controls_allowed, gas, accel))

  def test_brake_safety_check(self):
    for controls_allowed in [True, False]:
      for accel in np.arange(self.MIN_ACCEL - 1, self.MAX_ACCEL + 1, 0.01):
        accel = round(accel, 2)  # floats might not hit exact boundary conditions without rounding
        self.safety.set_controls_allowed(controls_allowed)
        send = self.MIN_ACCEL <= accel <= self.MAX_ACCEL if controls_allowed else accel == 0
        self.assertEqual(send, self._tx(self._send_gas_brake_msg(self.NO_GAS, accel)), (controls_allowed, accel))

  def test_block_aeb(self):
    for controls_allowed in [True, False]:
      self.safety.set_controls_allowed(controls_allowed)
      for aeb_signals in ({"AEB_STATUS": 1}, {"AEB_PREPARE": 1}, {"AEB_BRAKING": 1}):
        values = {"GAS_COMMAND": self.NO_GAS, "ACCEL_COMMAND": 0, **aeb_signals}
        msg = self.packer.make_can_msg_safety("ACC_CONTROL", self.PT_BUS, values)
        self.assertFalse(self._tx(msg), msg=aeb_signals)
      self.assertTrue(self._tx(self._send_gas_brake_msg(self.NO_GAS, 0)))


class TestHondaBoschRadarlessSafetyBase(TestHondaBoschSafetyBase, HondaBcanTurnSignalNotSentBase):
  """Base class for radarless Honda Bosch"""
  DBC = "honda_bosch_radarless_generated"

  PT_BUS = 0
  STEER_BUS = 0
  BUTTONS_BUS = 2  # camera controls ACC, need to send buttons on bus 2

  TX_MSGS = [[0xE4, 0], [0x296, 2], [0x33D, 0]]
  FWD_BLACKLISTED_ADDRS = {2: [0xE4, 0x33D]}
  RELAY_MALFUNCTION_ADDRS = {0: (0xE4, 0x33D)}  # STEERING_CONTROL


class TestHondaBoschRadarlessSafety(HondaPcmEnableBase, TestHondaBoschRadarlessSafetyBase):
  """
    Covers the Honda Bosch Radarless safety mode with stock longitudinal
  """
  SAFETY_PARAM = HondaSafetyFlags.RADARLESS


class TestHondaBoschRadarlessAltBrakeSafety(HondaPcmEnableBase, TestHondaBoschRadarlessSafetyBase, TestHondaBoschAltBrakeSafetyBase):
  """
    Covers the Honda Bosch Radarless safety mode with stock longitudinal and an alternate brake message
  """
  SAFETY_PARAM = HondaSafetyFlags.RADARLESS | HondaSafetyFlags.ALT_BRAKE


class TestHondaBoschRadarlessLongSafety(common.LongitudinalAccelSafetyTest, HondaButtonEnableBase,
                                        TestHondaBoschRadarlessSafetyBase):
  MAX_ACCEL = 3.5
  """
    Covers the Honda Bosch Radarless safety mode with longitudinal control
  """
  SAFETY_PARAM = HondaSafetyFlags.RADARLESS | HondaSafetyFlags.BOSCH_LONG

  TX_MSGS = [[0xE4, 0], [0x33D, 0], [0x1C8, 0], [0x30C, 0]]
  FWD_BLACKLISTED_ADDRS = {2: [0xE4, 0x33D, 0x1C8, 0x30C]}
  RELAY_MALFUNCTION_ADDRS = {0: (0xE4, 0x1C8, 0x30C, 0x33D)}

  def _accel_msg(self, accel):
    values = {
      "ACCEL_COMMAND": accel,
    }
    return self.packer.make_can_msg_safety("ACC_CONTROL", self.PT_BUS, values)

  def test_block_aeb(self):
    for controls_allowed in [True, False]:
      self.safety.set_controls_allowed(controls_allowed)
      for aeb_signals in ({"AEB_STATUS": 1}, {"AEB_PREPARE": 1}, {"AEB_BRAKING": 1}):
        values = {"ACCEL_COMMAND": 0, **aeb_signals}
        msg = self.packer.make_can_msg_safety("ACC_CONTROL", self.PT_BUS, values)
        self.assertFalse(self._tx(msg), msg=aeb_signals)
      self.assertTrue(self._tx(self._accel_msg(0)))

  # Longitudinal doesn't need to send buttons
  def test_spam_cancel_safety_check(self):
    pass


class TestHondaBoschCANFDSafetyBase(TestHondaBoschSafetyBase, HondaBcanTurnSignalNotSentBase):
  """Base class for CANFD Honda Bosch"""
  DBC = "honda_common_canfd_generated"

  PT_BUS = 0
  STEER_BUS = 0
  BUTTONS_BUS = 0

  TX_MSGS = [[0xE4, 0], [0x296, 0], [0x33D, 0]]
  FWD_BLACKLISTED_ADDRS = {2: [0xE4, 0x33D]}
  RELAY_MALFUNCTION_ADDRS = {0: (0xE4, 0x33D)}


class TestHondaBoschCANFDSafety(HondaPcmEnableBase, TestHondaBoschCANFDSafetyBase):
  """
    Covers the Honda Bosch CANFD safety mode with stock longitudinal
  """
  SAFETY_PARAM = HondaSafetyFlags.BOSCH_CANFD


class TestHondaBoschCANFDAltBrakeSafety(HondaPcmEnableBase, TestHondaBoschCANFDSafetyBase, TestHondaBoschAltBrakeSafetyBase):
  """
    Covers the Honda Bosch CANFD safety mode with stock longitudinal and an alternate brake message
  """
  SAFETY_PARAM = HondaSafetyFlags.BOSCH_CANFD | HondaSafetyFlags.ALT_BRAKE


class TestHondaBoschAolAxisSafety(unittest.TestCase):
  """Exact classic-CAN Bosch-long opt-in keeps native axes independent."""

  def setUp(self):
    self.fixture = TestHondaBoschLongSafety('test_diagnostics')
    self.fixture.setUp()
    self.safety = self.fixture.safety
    self.safety.set_safety_hooks(CarParams.SafetyModel.hondaBosch,
                                 HondaSafetyFlags.BOSCH_LONG | HondaSafetyFlags.AOL_BOSCH_LONG)
    self.safety.init_tests()
    self.safety.set_timer(1_000_000)
    self.fixture._rx(self.fixture._acc_state_msg(True))
    self.safety.set_aol_test_heartbeat(True)

  def _all_checked_rx(self):
    self.fixture._rx(self.fixture._acc_state_msg(True))
    self.fixture._rx(self.fixture._button_msg(Btn.NONE))
    self.fixture._rx(self.fixture._speed_msg(20))
    self.fixture._rx(self.fixture._powertrain_data_msg())

  def test_request_and_native_ack_are_separate(self):
    self.assertEqual(self.safety.aol_get_permission_mask(), 0)
    self.safety.aol_set_host_request(1)
    self.assertEqual(self.safety.aol_get_permission_mask(), 0)  # main alone is not complete RX health
    self._all_checked_rx()
    self.assertEqual(self.safety.aol_get_permission_mask(), 1)
    self.assertTrue(self.fixture._tx(self.fixture._send_steer_msg(0x100)))
    self.assertFalse(self.fixture._tx(self.fixture._send_gas_brake_msg(0, 1.0)))

    self.safety.set_controls_allowed(True)
    self.safety.aol_set_host_request(2)
    self.assertEqual(self.safety.aol_get_permission_mask(), 2)
    self.assertFalse(self.fixture._tx(self.fixture._send_steer_msg(0x100)))
    self.assertTrue(self.fixture._tx(self.fixture._send_gas_brake_msg(0, 1.0)))

    self.safety.aol_set_host_request(3)
    self.assertEqual(self.safety.aol_get_permission_mask(), 3)
    self.safety.aol_set_host_request(0)
    self.assertEqual(self.safety.aol_get_permission_mask(), 0)

  def test_timeout_main_cancel_and_heartbeat_fail_closed(self):
    self._all_checked_rx()
    self.safety.aol_set_host_request(3)
    self.safety.set_controls_allowed(True)
    self.safety.set_timer(1_300_001)
    self.assertEqual(self.safety.aol_get_permission_mask(), 0)
    self.safety.set_timer(1_400_000)
    self._all_checked_rx()
    self.safety.aol_set_host_request(3)
    self.assertEqual(self.safety.aol_get_permission_mask(), 3)
    self.fixture._rx(self.fixture._button_msg(Btn.CANCEL))
    self.assertEqual(self.safety.aol_get_permission_mask(), 0)
    self.safety.aol_set_host_request(1)
    self.safety.set_aol_test_heartbeat(False)
    self.assertEqual(self.safety.aol_get_permission_mask(), 0)

  def test_unsupported_honda_variants_never_get_aol_grant(self):
    self.safety.set_safety_hooks(CarParams.SafetyModel.hondaBosch,
                                 HondaSafetyFlags.BOSCH_LONG | HondaSafetyFlags.RADARLESS | HondaSafetyFlags.AOL_BOSCH_LONG)
    self.safety.init_tests()
    self.safety.set_aol_test_heartbeat(True)
    self.safety.aol_set_host_request(3)
    self.assertEqual(self.safety.aol_get_permission_mask(), 0)


if __name__ == "__main__":
  unittest.main()
