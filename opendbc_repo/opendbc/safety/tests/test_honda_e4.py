"""accord-e4-angle: the panda rule for the 9G Accord on the 0xE4 EPS in angle mode (honda.h + honda_e4.h).

Nidec word with HONDA_PARAM_ACCORD_E4 (2048): the Honda protocol-v3 angle rule (DRIVE 0x4C / STANDBY 0x0D, request bit
never, byte 3 0), measured angle from STEERING_SENSORS 0x156 (an RX check), the 9G vehicle model's 3.6 m/s^2 angle,
the jerk step capped by the per-frame jump table, the first target within one step of the wheel. Torque frames are
blocked outright on this car. Plain Nidec words are unchanged.
"""
import unittest

from opendbc.car import structs
from opendbc.car.honda.hondacan import honda_checksum
from opendbc.car.lateral import MAX_LATERAL_ACCEL
from opendbc.safety.tests.libsafety import libsafety_py

NIDEC = int(structs.CarParams.SafetyModel.hondaNidec)
E4 = 2048
PEDAL_WORD = 36        # Mat's 9G: pedal + NIDEC_ALT
AOL_WORD = 548         # ... with stock AOL (alternativeExperience 32)
SR, WB, SLIP = 17.5, 2.78, -0.0006033389  # honda_e4.h HONDA_E4_ANGLE_PARAMS
JUMP = ([0., 5., 8., 10., 12., 15., 20., 25., 30.], [40, 40, 31, 25, 19, 10, 10, 10, 10])


def interp(x, xp, fp):
  if x <= xp[0]:
    return fp[0]
  for i in range(1, len(xp)):
    if x <= xp[i]:
      return fp[i - 1] + (fp[i] - fp[i - 1]) * (x - xp[i - 1]) / (xp[i] - xp[i - 1])
  return fp[-1]


def lim_can(v_ms):
  """the panda's 3.6 m/s^2 angle, 0.1 deg, evaluated at speed - 1 m/s, +1 count"""
  s = max(v_ms - 1., 1.)
  deg = MAX_LATERAL_ACCEL / s ** 2 * SR * WB * (1. - SLIP * s ** 2) * 57.29577951308232
  return int(min(deg * 10, 5000.) + 1)


def step_can(v_ms):
  s = max(v_ms - 1., 1.)
  deg = MAX_LATERAL_ACCEL / s ** 2 * SR * WB * (1. - SLIP * s ** 2) * 57.29577951308232
  return int(min(min(deg * 10, 5000.) / 100., interp(s, *JUMP)) + 1)


class TestHondaE4Angle(unittest.TestCase):
  WORD = PEDAL_WORD | E4

  def setUp(self):
    self.safety = libsafety_py.libsafety
    self.assertEqual(self.safety.set_safety_hooks(NIDEC, self.WORD), 0)
    self.safety.init_tests()
    self.safety.set_timer(1_000_000)
    self.ctr = {}

  def rx(self, addr, dat):
    ctr = self.ctr[addr] = (self.ctr.get(addr, -1) + 1) & 3
    dat = bytearray(dat)
    dat[-1] = (dat[-1] & 0xC0) | (ctr << 4)
    dat[-1] |= honda_checksum(addr, None, dat)
    return self.safety.safety_rx_hook(libsafety_py.make_CANPacket(addr, 0, bytes(dat)))

  def wheel(self, raw):
    w = raw & 0xFFFF
    return self.rx(0x156, [w >> 8, w & 0xFF, 0, 0, 0, 0])   # STEERING_SENSORS, 6 bytes, counter/checksum in byte 5

  def speed(self, v_ms):
    raw = int(round(v_ms * 3.6 * 100))
    return self.rx(0x158, [(raw >> 8) & 0xFF, raw & 0xFF, 0, 0, 0, 0, 0, 0])

  def frame(self, target, b2=0x4C, b3=0):
    t = target & 0xFFFF
    dat = bytearray([t >> 8, t & 0xFF, b2, b3, 0])
    dat[4] = honda_checksum(0xE4, None, dat)
    return self.safety.safety_tx_hook(libsafety_py.make_CANPacket(0xE4, 0, bytes(dat)))

  def start(self, v_ms, meas=0):
    for _ in range(6):
      self.speed(v_ms)
      self.wheel(meas)
    self.safety.set_controls_allowed(True)
    self.assertTrue(self.frame(0, 0x0D))  # STANDBY: the next target starts from the wheel

  def test_word_is_angle_mode_with_the_9g_rx_check(self):
    # the E4 word installs the 0x156 RX check: steering needs a fresh measured angle
    self.start(20.)
    self.assertTrue(self.frame(2))  # 20 m/s: the jerk step is 0.34 deg per frame
    self.safety.set_timer(1_000_000 + 60_000)  # 0x156 older than 50 ms
    self.assertFalse(self.frame(2))

  def test_standby_and_idle(self):
    self.safety.set_controls_allowed(False)
    self.assertTrue(self.frame(0, 0x0D))          # STANDBY while not allowed
    self.assertFalse(self.frame(5, 0x4C))         # no target while not allowed
    self.assertFalse(self.frame(5, 0x0D))         # STANDBY carries target 0 only
    self.assertFalse(self.frame(0, 0x0C))         # no YIELD frame
    self.assertTrue(self.frame(0, 0x00))          # a plain zero frame is not steering

  def test_never_torque(self):
    # the request bit (byte 2 bit 7) never goes out on this car, allowed or not, with any target
    self.start(20.)
    for target in (0, 1, -1, 100):
      self.assertFalse(self.frame(target, 0x80))
      self.assertFalse(self.frame(target, 0xCC))
    self.safety.set_controls_allowed(False)
    self.assertFalse(self.frame(5, 0x80))

  def test_byte3_zero(self):
    self.start(20.)
    self.assertFalse(self.frame(0, 0x4C, b3=1))

  def test_first_target_near_the_wheel(self):
    for v in (3., 10., 25.):
      self.setUp()
      self.start(v, meas=-100)
      st = step_can(v)
      self.assertFalse(self.frame(-100 + st + 2), v)
      self.setUp()
      self.start(v, meas=-100)
      self.assertTrue(self.frame(-100 + st - 1), v)

  def test_step_limit(self):
    for v in (2., 6., 10., 15., 25., 33.):
      self.setUp()
      self.start(v)
      st = step_can(v)
      t = 0
      for _ in range(5):
        t += st - 1
        self.wheel(t)
        self.assertTrue(self.frame(t), (v, t))
      self.assertFalse(self.frame(t + st + 2), v)

  def test_accel_limit(self):
    for v in (8., 15., 25., 33.):
      self.setUp()
      lim = lim_can(v)
      self.start(v, meas=lim - 3)
      self.assertTrue(self.frame(lim - 3), v)
      self.wheel(lim + 5)
      self.assertFalse(self.frame(lim + 2), v)

  def test_violation_restarts_from_the_wheel(self):
    self.start(20.)
    self.assertFalse(self.frame(400))
    self.wheel(0)
    self.assertTrue(self.frame(3))

  def test_0x14a_and_0x6a2_never_feed_the_angle(self):
    # the Clarity's 0x14A and the profile cars' 0x6A2 are not this car's angle: only 0x156 moves it
    self.start(20., meas=0)
    dat = bytearray([0x03, 0xE8, 0, 0, 0, 0, 0x03, 0x00])  # 100 deg
    dat[7] |= honda_checksum(0x6A2, None, dat)
    self.safety.safety_rx_hook(libsafety_py.make_CANPacket(0x6A2, 0, bytes(dat)))
    self.assertFalse(self.frame(995))
    self.assertTrue(self.frame(2))


class TestHondaE4AngleAol(unittest.TestCase):
  """Mat's word with stock AOL (548 | 2048 = 2596, alternativeExperience 32): the hooks accept it and the E4 angle rule
  is the 0xE4 rule. (The AOL lateral grant itself is test_honda_nidec_interceptor_aol.py's.)"""

  def setUp(self):
    self.safety = libsafety_py.libsafety
    self.safety.set_alternative_experience(32)
    self.assertEqual(self.safety.set_safety_hooks(NIDEC, AOL_WORD | E4), 0)
    self.safety.init_tests()

  def tearDown(self):
    self.safety.set_alternative_experience(0)

  def tx(self, target, b2):
    t = target & 0xFFFF
    dat = bytearray([t >> 8, t & 0xFF, b2, 0, 0])
    dat[4] = honda_checksum(0xE4, None, dat)
    return self.safety.safety_tx_hook(libsafety_py.make_CANPacket(0xE4, 0, bytes(dat)))

  def test_angle_rule_on_the_aol_word(self):
    self.safety.set_controls_allowed(True)
    self.assertTrue(self.tx(0, 0x0D))     # STANDBY
    self.assertFalse(self.tx(16, 0x80))   # a torque frame: never on the E4 car
    self.assertFalse(self.tx(5, 0x4C))    # DRIVE without the lateral grant / measured angle


class TestPlainNidecUnchanged(unittest.TestCase):
  def test_plain_word_takes_torque_frames(self):
    safety = libsafety_py.libsafety
    self.assertEqual(safety.set_safety_hooks(NIDEC, PEDAL_WORD), 0)
    safety.init_tests()
    safety.set_controls_allowed(True)
    dat = bytearray([0x00, 0x10, 0x80, 0, 0])
    dat[4] = honda_checksum(0xE4, None, dat)
    self.assertTrue(safety.safety_tx_hook(libsafety_py.make_CANPacket(0xE4, 0, bytes(dat))))

  def test_e4_bit_ignored_with_the_meps_angle_bit(self):
    # 4096 | 2048: the MEPS angle rule (Clarity, 0x14A), never the E4 one
    safety = libsafety_py.libsafety
    self.assertEqual(safety.set_safety_hooks(NIDEC, PEDAL_WORD | E4 | 4096), 0)
    safety.init_tests()
    safety.set_controls_allowed(True)
    safety.set_timer(1_000_000)
    for i in range(6):
      dat = bytearray([0, 0, 0, 0, 0, (i & 3) << 4])
      dat[5] |= honda_checksum(0x156, None, dat)
      safety.safety_rx_hook(libsafety_py.make_CANPacket(0x156, 0, bytes(dat)))
    dat = bytearray([0, 5, 0x4C, 0, 0])
    dat[4] = honda_checksum(0xE4, None, dat)
    self.assertFalse(safety.safety_tx_hook(libsafety_py.make_CANPacket(0xE4, 0, bytes(dat))))  # no fresh 0x14A


if __name__ == "__main__":
  unittest.main()
