"""Panda rule for the Honda 9G Accord on the 0xE4 EPS, honda_e4.h.

With the ACCORD_E4 bit (16384) on the Nidec word, every 0xE4 frame must keep |STEER_TORQUE| <= 3840 and move at most
116 counts per frame from the last allowed one (a cut to 0 always passes), on top of the plain Nidec rule (zero
torque unless lateral controls are allowed). The bit changes no other Nidec decision, never combines with the TI bit,
and plain Nidec words keep the upstream behavior.
"""
import re
import unittest
from pathlib import Path

from opendbc.can import CANPacker
from opendbc.car import structs
from opendbc.car.honda.accord_e4 import E4_SAFETY_PARAM, E4_STEER_MAX
from opendbc.car.honda.nidec_interceptor import create_command
from opendbc.car.honda.values import CarControllerParams, HondaSafetyFlags
from opendbc.safety.tests.libsafety import libsafety_py

DBC = "honda_accord_2017_can_ext_generated"
E4 = E4_SAFETY_PARAM
TI = int(HondaSafetyFlags.TORQUE_INTERCEPTOR)
MODES = Path(__file__).parents[1] / "modes"
NIDEC = structs.CarParams.SafetyModel.hondaNidec


def header_define(name):
  m = re.search(rf"#define {name} (\d+)", (MODES / "honda_e4.h").read_text())
  return int(m.group(1))


MAX_STEER = header_define("HONDA_E4_MAX_STEER")
MAX_RATE = header_define("HONDA_E4_MAX_RATE")


class TestHondaE4(unittest.TestCase):
  def setUp(self):
    self.safety = libsafety_py.libsafety
    self.packer = CANPacker(DBC)

  def init(self, word, experience=0, allowed=True):
    self.safety.set_alternative_experience(experience)
    self.assertEqual(self.safety.set_safety_hooks(NIDEC, word), 0)
    self.safety.init_tests()
    self.safety.set_controls_allowed(allowed)

  def tearDown(self):
    self.safety.set_alternative_experience(0)

  def e4(self, torque, request=True, bus=0):
    msg = self.packer.make_can_msg("STEERING_CONTROL", bus, {"STEER_TORQUE": torque, "STEER_TORQUE_REQUEST": request})
    return self.safety.safety_tx_hook(libsafety_py.make_CANPacket(msg[0], msg[2], msg[1]))

  def ramp_to(self, target):
    v = 0
    while v != target:
      v += max(-MAX_RATE, min(MAX_RATE, target - v))
      self.assertTrue(self.e4(v), v)

  def test_constants_match_the_car(self):
    self.assertEqual(MAX_STEER, E4_STEER_MAX)
    self.assertEqual(MAX_STEER, 3840)
    self.assertEqual(E4, 16384)
    # controller rate (full scale in 1/STEER_DELTA_UP s) + 1 count of int() truncation
    self.assertEqual(MAX_RATE, int(E4_STEER_MAX * CarControllerParams.STEER_DELTA_UP / 100) + 1)

  def test_max_steer(self):
    for word in (4 | E4, 36 | E4):
      for sign in (1, -1):
        self.init(word)
        self.ramp_to(sign * MAX_STEER)
        self.assertFalse(self.e4(sign * (MAX_STEER + 1)), word)
        # after a violation the next frame is measured from 0
        self.assertFalse(self.e4(sign * MAX_STEER))
        self.assertTrue(self.e4(sign * MAX_RATE))

  def test_rate_up_down_and_sign_flip(self):
    self.init(36 | E4)
    self.assertTrue(self.e4(MAX_RATE))
    self.assertTrue(self.e4(2 * MAX_RATE))
    self.assertFalse(self.e4(3 * MAX_RATE + 1))
    self.init(36 | E4)
    self.ramp_to(1000)
    self.assertTrue(self.e4(1000 - MAX_RATE))
    self.assertFalse(self.e4(1000 - 3 * MAX_RATE))
    self.init(36 | E4)
    self.ramp_to(100)
    self.assertTrue(self.e4(100 - MAX_RATE))   # crosses zero within the rate
    self.init(36 | E4)
    self.ramp_to(100)
    self.assertFalse(self.e4(-100))            # 200-count flip

  def test_cut_to_zero_always_allowed(self):
    self.init(36 | E4)
    self.ramp_to(-3000)
    self.assertTrue(self.e4(0, request=False))
    # and the next ramp starts from 0
    self.assertFalse(self.e4(-3000))
    self.assertTrue(self.e4(-MAX_RATE))

  def test_no_torque_without_permission(self):
    self.init(36 | E4, allowed=False)
    self.assertTrue(self.e4(0, request=False))
    for torque in (1, -1, MAX_RATE, -MAX_STEER):
      self.assertFalse(self.e4(torque), torque)

  def test_bus_and_relay(self):
    self.init(36 | E4)
    self.assertTrue(self.e4(0, bus=0))
    for bus in (1, 2):
      self.assertFalse(self.e4(0, bus=bus), bus)

  def test_plain_nidec_unchanged(self):
    # without the bit: no magnitude or rate check (upstream Nidec), so other Nidec cars keep 4096 and beyond
    for word in (4, 36):
      self.init(word)
      self.assertTrue(self.e4(4096))
      self.assertTrue(self.e4(-4096))

  def test_stock_aol_word_sees_the_base_word(self):
    # 548|E4 with experience 32 configures stock AOL exactly like 548 (the bit is stripped first)
    for word in (548, 548 | E4):
      self.init(word, experience=32)
    results = {}
    for word in (548, 548 | E4):
      self.init(word, experience=32)
      results[word] = (self.e4(0, request=False), self.e4(MAX_RATE), self.safety.get_controls_allowed())
    self.assertEqual(results[548], results[548 | E4])
    self.assertTrue(results[548][0])

  def test_ti_bit_wins(self):
    # never both; with both set the E4 rule is off and the TI word is what the car runs
    self.init(36 | E4 | TI)
    self.assertTrue(self.e4(4000))

  def test_pedal_unaffected(self):
    for word, experience in ((36 | E4, 0), (548 | E4, 32)):
      self.init(word, experience=experience)
      self.assertTrue(self.safety.safety_tx_hook(libsafety_py.make_CANPacket(*(lambda m: (m[0], m[2], m[1]))(
        create_command(self.packer, 0.0, 0)))), word)

  def test_e4_bit_is_no_other_honda_param(self):
    params = {}
    for path in sorted(MODES.glob("honda*.h")):
      for name, value in re.findall(r"\bHONDA_PARAM_(\w+)\s*=?\s*(0x[0-9a-fA-F]+|\d+)U?\b", path.read_text(encoding="utf-8")):
        params.setdefault(name, set()).add(int(value, 0))
    self.assertEqual(params.pop("ACCORD_E4"), {E4})
    self.assertGreater(len(params), 3)
    for name, values in params.items():
      for value in values:
        self.assertFalse(value & E4, name)


if __name__ == "__main__":
  unittest.main()
