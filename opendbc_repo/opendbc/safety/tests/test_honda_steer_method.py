"""accord-combined-7.1.0: the 9G steering method on the Nidec panda word (honda.h honda_nidec_init).

  angle  HONDA_PARAM_ANGLE (4096) + the Accord's angle profile 9 (bit 13 + bit 8): angle EPS frames; bit 15 is a profile bit
  ti     HONDA_PARAM_TORQUE_INTERCEPTOR (32768) without the angle bit: 0x249 allowed
  ssv3   neither: torque 0xE4 with the SSV3 option nibble

Cross-method negatives: a word can not carry another method's frames (TI 0x249 only on the TI word; the angle DRIVE
marker 0x4C never on the TI / SSV3 words; SSV3 options only on the SSV3 word; ARM 2 never on the TI word).
"""
import unittest

from opendbc.car import structs
from opendbc.car.honda.angle_profiles import ANGLE_PROFILES, safety_param_bits
from opendbc.car.honda.values import CAR
from opendbc.safety.tests.libsafety import libsafety_py

ALT = 4            # NIDEC_ALT (the 9G's SCM_BUTTONS)
PEDAL = 32         # GAS_INTERCEPTOR
TI_BIT = 32768
ANGLE_BIT = 4096
ACCORD_PROFILE_BITS = safety_param_bits(ANGLE_PROFILES[CAR.HONDA_ACCORD_9G])

WORDS = {
  "ti": ALT | PEDAL | TI_BIT,
  "ssv3": ALT | PEDAL,
  "angle": ALT | PEDAL | ANGLE_BIT | ACCORD_PROFILE_BITS,
}


def e4(byte2, torque=0, byte3=0):
  raw = torque & 0xFFFF
  return 0xE4, bytes(((raw >> 8) & 0xFF, raw & 0xFF, byte2, byte3, 0x00)), 0


def ti_neutral():
  raw = 2048
  return 0x249, bytes(((raw >> 8) & 0x0F, raw & 0xFF, (raw >> 8) & 0x0F, raw & 0xFF, 0xC4, 0x61, 0xCE, 0x60)), 0


class TestHondaSteerMethod(unittest.TestCase):
  def setUp(self):
    self.safety = libsafety_py.libsafety

  def init(self, word):
    self.safety.set_alternative_experience(0)
    self.assertEqual(self.safety.set_safety_hooks(structs.CarParams.SafetyModel.hondaNidec, word), 0)
    self.safety.init_tests()
    self.safety.set_controls_allowed(False)

  def tx(self, message):
    addr, data, bus = message
    return self.safety.safety_tx_hook(libsafety_py.make_CANPacket(addr, bus, data))

  def test_accord_angle_word_has_no_ti_bit(self):
    self.assertEqual(WORDS["angle"] & TI_BIT, 0)
    self.assertNotEqual(ACCORD_PROFILE_BITS, 0)

  def test_ti_frames_only_on_the_ti_word(self):
    for method, word in WORDS.items():
      self.init(word)
      self.assertEqual(self.tx(ti_neutral()), method == "ti", method)

  def test_bit_15_is_an_angle_profile_bit_with_the_angle_bit(self):
    # profile 4/5/6/7 words carry bit 15; with the angle bit it is never the TI
    self.init(ALT | PEDAL | ANGLE_BIT | TI_BIT)
    self.assertFalse(self.tx(ti_neutral()))

  def test_angle_drive_marker_never_on_the_torque_words(self):
    for method in ("ti", "ssv3"):
      self.init(WORDS[method])
      self.assertFalse(self.tx(e4(0x4C)), method)          # angle DRIVE, zero target
      self.assertFalse(self.tx(e4(0x4C, torque=100)), method)

  def test_zero_torque_frames_pass_on_the_torque_words(self):
    for method in ("ti", "ssv3"):
      self.init(WORDS[method])
      self.assertTrue(self.tx(e4(0x00)), method)
      self.assertTrue(self.tx(e4(0x80)), method)           # request bit, zero torque (TI path while latActive)

  def test_ssv3_options_only_on_the_ssv3_word(self):
    for options in (0x01, 0x04, 0x08, 0x0C, 0x0D):
      self.init(WORDS["ssv3"])
      self.assertTrue(self.tx(e4(0x80 | options)), hex(options))
      self.init(WORDS["ti"])
      # the marker-3 nibble (0x0C/0x0D) and ARM 2 (0x08) are refused on the TI word
      self.assertEqual(self.tx(e4(0x80 | options)), ((options >> 2) & 3) not in (2, 3), hex(options))

  def test_ssv3_word_refuses_byte2_bits_6_to_4(self):
    self.init(WORDS["ssv3"])
    for byte2 in (0x10, 0x20, 0x40, 0x4C, 0xCC):
      self.assertFalse(self.tx(e4(byte2)), hex(byte2))

  def test_no_torque_without_permission_on_the_torque_words(self):
    for method in ("ti", "ssv3"):
      self.init(WORDS[method])
      self.assertFalse(self.tx(e4(0x80, torque=200)), method)

  def test_angle_word_refuses_torque_frames(self):
    # the angle word's 0xE4 is the angle rule's (honda_angle_tx_violation): a torque frame with torque never passes
    self.init(WORDS["angle"])
    self.assertFalse(self.tx(e4(0x80, torque=200)))


if __name__ == "__main__":
  unittest.main()
