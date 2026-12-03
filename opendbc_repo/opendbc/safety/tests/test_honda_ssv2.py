"""7V2: panda rule for STEERING_CONTROL (0xE4) to the 9G Accord SSV2 board on the camera bus (bus 2).

Port of the starpilot-2017-accord-ssv2-dom panda tests (6.x test_honda.py, 4f3bd73b1d) to the 7.0 safety model:
{0xE4, 2, 5} is in the plain Nidec TX lists (with and without the pedal interceptor), has no relay check, and gets
exactly the bus-0 steer rule (zero torque unless lateral controls are allowed).
"""
import unittest

from opendbc.can import CANPacker
from opendbc.car import structs
from opendbc.car.honda.values import HondaSafetyFlags
from opendbc.safety.tests.libsafety import libsafety_py

NIDEC = structs.CarParams.SafetyModel.hondaNidec
WORD_9G = int(HondaSafetyFlags.NIDEC_ALT)                                              # 4
WORD_9G_PEDAL = int(HondaSafetyFlags.NIDEC_ALT | HondaSafetyFlags.GAS_INTERCEPTOR)     # 36
WORD_CIVIC = 0
STEER_VALUES = (0, 1, -1, 5, -5, 239, -239, 240, 0x1000, -3840, 0x7FFF, -0x8000)


class TestHondaSSV2Steering(unittest.TestCase):
  def init(self, word):
    self.safety = libsafety_py.libsafety
    self.assertEqual(self.safety.set_safety_hooks(NIDEC, word), 0)
    self.safety.init_tests()
    self.safety.set_timer(0)
    alt = bool(word & int(HondaSafetyFlags.NIDEC_ALT))
    self.packer = CANPacker("acura_ilx_2016_can_generated" if alt else "honda_civic_touring_2016_can_generated")

  def steer(self, torque, bus=2, request=None):
    values = {"STEER_TORQUE": torque, "STEER_TORQUE_REQUEST": int(torque != 0) if request is None else request}
    addr, dat, bus = self.packer.make_can_msg("STEERING_CONTROL", bus, values)
    return libsafety_py.make_CANPacket(addr, bus, dat)

  def tx(self, packet):
    return self.safety.safety_tx_hook(packet)

  def test_camera_bus_steer_check(self):
    # same rule as bus 0: zero torque is always allowed, non-zero only with controls allowed
    for word in (WORD_9G, WORD_9G_PEDAL, WORD_CIVIC):
      self.init(word)
      for controls_allowed in (False, True):
        self.safety.set_controls_allowed(controls_allowed)
        for torque in STEER_VALUES:
          for bus in (0, 2):
            self.assertEqual(controls_allowed or torque == 0, self.tx(self.steer(torque, bus)), (word, controls_allowed, torque, bus))

  def test_request_bit_alone_is_not_torque(self):
    # the check looks at the torque bytes: a request bit with zero torque goes out like on bus 0
    self.init(WORD_9G_PEDAL)
    self.safety.set_controls_allowed(False)
    for bus in (0, 2):
      self.assertTrue(self.tx(self.steer(0, bus, request=1)))

  def test_camera_bus_matches_car_bus_after_disengage(self):
    self.init(WORD_9G_PEDAL)
    self.safety.set_controls_allowed(True)
    self.assertTrue(self.tx(self.steer(100, 2)))
    self.safety.set_controls_allowed(False)
    for bus in (0, 2):
      self.assertFalse(self.tx(self.steer(100, bus)))
      self.assertTrue(self.tx(self.steer(0, bus)))

  def test_wrong_length_or_bus(self):
    self.init(WORD_9G_PEDAL)
    self.safety.set_controls_allowed(True)
    for length in (4, 6, 8):
      self.assertFalse(self.tx(libsafety_py.make_CANPacket(0xE4, 2, bytes(length))), length)
    self.assertTrue(self.tx(libsafety_py.make_CANPacket(0xE4, 2, bytes(5))))
    # still nothing on bus 1 or 3
    for bus in (1, 3):
      self.assertFalse(self.tx(libsafety_py.make_CANPacket(0xE4, bus, bytes(5))), bus)

  def test_no_relay_check_on_bus_2(self):
    # 0xE4 seen on bus 2 (the board, or our own frame echoed) is not a relay malfunction; bus 0 still is
    self.init(WORD_9G_PEDAL)
    self.safety.safety_rx_hook(libsafety_py.make_CANPacket(0xE4, 2, bytes(5)))
    self.assertFalse(self.safety.get_relay_malfunction())
    self.safety.safety_rx_hook(libsafety_py.make_CANPacket(0xE4, 0, bytes(5)))
    self.assertTrue(self.safety.get_relay_malfunction())

  def test_forwarding_unchanged(self):
    # the camera's own 0xE4 is still blocked toward the car, and car-side 0xE4 still reaches the camera bus
    self.init(WORD_9G_PEDAL)
    self.assertEqual(-1, self.safety.safety_fwd_hook(2, 0xE4))
    self.assertEqual(2, self.safety.safety_fwd_hook(0, 0xE4))

  def test_torque_interceptor_word_has_no_bus_2_steer(self):
    # the TI lists (honda_ti.h) are unchanged: a TI word never allows 0xE4 on bus 2. The 7V2 car side never sets
    # the TI bit (ti_supported is False with SERIAL_STEERING_V2), so the SSV2 car never runs these lists.
    self.init(WORD_9G_PEDAL | int(HondaSafetyFlags.TORQUE_INTERCEPTOR))
    self.safety.set_controls_allowed(True)
    self.assertFalse(self.tx(self.steer(0, 2)))
    self.assertTrue(self.tx(self.steer(0, 0)))


if __name__ == "__main__":
  unittest.main()
