"""T2F Accord (angle profile 9, Nidec alt, stock AOL) hard-override grace (V14-NOSTALL 2026-12-14, Mat approved 06:50Z).

panda's stock-AOL policy withdraws lateral on the EPS status frame that reports 2 (hard driver override). The host reads the
same frame, so the DRIVE frame for the next slot is already on its way: route 73 had 94 of them blocked. Exactly one 0xE4
after the 0/3/4 -> 2 edge may still pass as DRIVE, only within 15 ms, only if the previous 0xE4 was a valid DRIVE frame and
lateral would be allowed with every other input unchanged, and the frame still meets every angle / byte-3 rule. Everything
else stays as strict as before: the 2nd frame, other status edges, late frames, other withdrawals."""
import unittest

from opendbc.car import structs
from opendbc.car.honda.angle_profiles import ANGLE_PROFILES, safety_param_bits
from opendbc.car.honda.hondacan import honda_checksum
from opendbc.car.honda.values import CAR, HondaSafetyFlags
from opendbc.safety.tests.test_honda_stock_aol import TestHondaStockAol
from opendbc.safety.tests.libsafety import libsafety_py

PROFILE = ANGLE_PROFILES[CAR.HONDA_ACCORD_9G]
WORD = int(HondaSafetyFlags.NIDEC_ALT | HondaSafetyFlags.MEPS_ANGLE | safety_param_bits(PROFILE))
CASE = ("accord-9g-angle", int(structs.CarParams.SafetyModel.hondaNidec), WORD, 0, "honda_accord_2017_can_ext_generated", True,
        "GEARBOX_AUTO", 8)
DRIVE, STANDBY = 0x4C, 0x0D


class TestAccordOverrideGrace(unittest.TestCase):
  configure = TestHondaStockAol.configure
  packet = TestHondaStockAol.packet
  stream = TestHondaStockAol.stream
  normal_engage = TestHondaStockAol.normal_engage
  tearDown = TestHondaStockAol.tearDown

  def setUp(self):
    self.assertEqual(PROFILE.index, 9)
    self.configure(CASE)
    self.t = 1_000_000
    self.ctr = 0
    self.tick(0)
    self.normal_engage()
    self.safety.aol_set_host_request(3)
    self.assertEqual(self.safety.aol_get_permission_mask(), 3)
    for _ in range(3):
      self.tick()
      self.assertTrue(self.e4(0))

  def lin(self, raw=0):
    self.ctr = (self.ctr + 1) & 3
    w = raw & 0xFFFF
    dat = bytearray([w >> 8, w & 0xFF, w >> 8, w & 0xFF, 0, 0, 0x03, self.ctr << 4])
    dat[7] |= honda_checksum(0x6A2, None, dat)
    self.assertTrue(self.safety.safety_rx_hook(libsafety_py.make_CANPacket(0x6A2, 0, bytes(dat))))

  def tick(self, dt_us=10_000, eps=0):
    """One 10 ms slot: the car's frames (EPS status `eps`), a fresh 0x6A2, the host's request."""
    self.t += dt_us
    self.safety.set_timer(self.t)
    self.stream(eps=eps, cruise=1)
    self.lin()

  def status(self, eps, dt_us=0):
    """Only the EPS status frame (the edge), `dt_us` after the last slot."""
    self.t += dt_us
    self.safety.set_timer(self.t)
    self.assertTrue(self.safety.safety_rx_hook(self.packet("STEER_STATUS", {"STEER_STATUS": eps, "STEER_TORQUE_SENSOR": 0})))

  def e4(self, target, b2=DRIVE, b3=0, dt_us=3_000):
    self.t += dt_us
    self.safety.set_timer(self.t)
    t = target & 0xFFFF
    dat = bytearray([t >> 8, t & 0xFF, b2, b3, 0])
    dat[4] = honda_checksum(0xE4, None, dat)
    return self.safety.safety_tx_hook(libsafety_py.make_CANPacket(0xE4, 0, bytes(dat)))

  def test_exactly_one_frame_after_the_override_edge(self):
    self.status(2)
    self.assertEqual(self.safety.aol_get_permission_mask() & 1, 0)    # lateral withdrawn on the edge
    self.assertTrue(self.e4(0))       # the frame already on its way
    self.assertFalse(self.e4(0))      # the 2nd frame: blocked as before
    self.assertFalse(self.e4(0))
    self.assertTrue(self.e4(0, STANDBY))

  def test_status_staying_2_never_rearms(self):
    self.status(2)
    self.assertTrue(self.e4(0))
    for _ in range(5):
      self.tick(eps=2)
      self.assertFalse(self.e4(0))

  def test_grace_expires_after_15_ms(self):
    self.status(2)
    self.assertFalse(self.e4(0, dt_us=15_001))

  def test_within_15_ms_passes(self):
    self.status(2)
    self.assertTrue(self.e4(0, dt_us=15_000))

  def test_any_frame_consumes_it(self):
    self.status(2)
    self.assertTrue(self.e4(0, STANDBY))
    self.assertFalse(self.e4(0))

  def test_needs_a_valid_drive_frame_just_before(self):
    self.assertTrue(self.e4(0, STANDBY))     # the last frame before the edge was not steering
    self.status(2)
    self.assertFalse(self.e4(0))

  def test_after_a_blocked_frame_no_grace(self):
    self.assertFalse(self.e4(400))           # a violation (step from the wheel at 0): the next must start from the wheel
    self.status(2)
    self.assertFalse(self.e4(0))

  def test_grace_frame_keeps_every_angle_and_byte3_rule(self):
    for target, b3 in ((300, 0), (0, 0xA0), (0, 0xC2), (0, 0xBC)):
      with self.subTest(target=target, b3=hex(b3)):
        self.setUp()
        self.status(2)
        self.assertFalse(self.e4(target, b3=b3))
        self.assertFalse(self.e4(0))
    self.setUp()
    self.status(2)
    self.assertTrue(self.e4(0, b3=0xB8))     # a select is fine on DRIVE

  def test_only_the_lateral_to_override_edge(self):
    for before, after in ((0, 6), (0, 7), (0, 5), (3, 6), (0, 1), (0, 15)):
      with self.subTest(before=before, after=after):
        self.setUp()
        self.tick(eps=before)
        self.assertTrue(self.e4(0))
        self.status(after)
        self.assertFalse(self.e4(0))
    for before in (3, 4):
      with self.subTest(before=before, after=2):
        self.setUp()
        self.tick(eps=before)
        self.assertTrue(self.e4(0))
        self.status(2)
        self.assertTrue(self.e4(0))
        self.assertFalse(self.e4(0))

  def test_other_withdrawals_get_no_grace(self):
    # host request dropped together with the edge
    self.safety.aol_set_host_request(0)
    self.status(2)
    self.assertFalse(self.e4(0))
    # main off (permission gone for a reason other than the EPS status), then the edge
    self.setUp()
    self.assertTrue(self.safety.safety_rx_hook(self.packet("SCM_BUTTONS", {"CRUISE_BUTTONS": 0, "CRUISE_SETTING": 0,
                                                                            "MAIN_ON": 0})))
    self.status(2)
    self.assertFalse(self.e4(0))

  def test_recovery_needs_a_lateral_status_again(self):
    self.status(2)
    self.assertTrue(self.e4(0))
    self.assertFalse(self.e4(0))
    self.tick(eps=0)
    self.assertTrue(self.e4(0, STANDBY))
    self.assertTrue(self.e4(0))              # lateral back: steering from the wheel again


if __name__ == "__main__":
  unittest.main()
