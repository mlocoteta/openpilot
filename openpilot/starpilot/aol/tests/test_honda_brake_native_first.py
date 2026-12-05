"""Classic Bosch openpilot-long brake that the panda sees before Card: an ordinary disengage, never controlsMismatch.

Route 0000007e--68d5940c55 segment 1, 67.88 s (Accord, safety word 2083): the brake frame reached the panda between
pandad's health read (controls allowed) and its native permission read (LONG withdrawn, LAT granted), 15 ms before
the carState that carried the pedal. Same full parser/Card/SelfdriveD/Controls/native harness as the recovery lifecycle.
"""
import unittest

from opendbc.car.honda.values import CAR
from openpilot.starpilot.aol.tests.honda_native_fixture import honda_native_pair
from openpilot.starpilot.aol.tests import test_honda_recovery_lifecycle as lifecycle


class TestHondaBrakeNativeFirst(unittest.TestCase):
  # Borrows the caller through its module: importing or subclassing the class would re-run every recovery case.
  run_current_caller = lifecycle.TestHondaCurrentCaller.run_current_caller

  @classmethod
  def setUpClass(cls):
    super().setUpClass()
    cls.honda_native_origins = cls.enterClassContext(honda_native_pair())

  def run_crv(self, **kwargs):
    self.run_current_caller(candidate=CAR.HONDA_CRV_5G, word=2083, alpha=True, alternate_brake=True, **kwargs)

  def test_latched_brake_after_both_reads(self):
    self.run_crv(brake_race=True)

  def test_latched_brake_between_health_and_native_read(self):
    self.run_crv(brake_race='health_first')

  def test_lkas_armed_brake_between_health_and_native_read(self):
    self.run_crv(brake_race='health_first', arm_only='armed')

  def test_lkas_unarmed_ordinary_brake(self):
    self.run_crv(arm_only='unarmed')

  def test_lkas_unarmed_brake_after_both_reads(self):
    self.run_crv(brake_race=True, arm_only='unarmed')

  def test_lkas_unarmed_brake_between_health_and_native_read(self):
    self.run_crv(brake_race='health_first', arm_only='unarmed')
