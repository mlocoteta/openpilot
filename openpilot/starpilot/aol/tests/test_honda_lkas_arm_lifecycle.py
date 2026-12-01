"""Master setting off, LKAS mapped to Always On Lateral: the full parser/Card/SelfdriveD/Controls/native lifecycle.

Without a press it is ordinary openpilot: the brake ends steering and speed control, also when the panda sees the
pedal before Card does. With a press at tick 30 the latch behaves as it does with the master setting on.
"""
import unittest

from opendbc.car.honda.values import CAR
from openpilot.starpilot.aol.tests.honda_native_fixture import honda_native_pair
from openpilot.starpilot.aol.tests import test_honda_recovery_lifecycle as lifecycle


class TestHondaLkasArmLifecycle(unittest.TestCase):
  # Borrows the caller through its module: importing or subclassing the class would re-run every recovery case.
  run_current_caller = lifecycle.TestHondaCurrentCaller.run_current_caller

  @classmethod
  def setUpClass(cls):
    super().setUpClass()
    cls.honda_native_origins = cls.enterClassContext(honda_native_pair())

  def run_civic(self, **kwargs):
    self.run_current_caller(candidate=CAR.HONDA_CIVIC_BOSCH, word=2082, alpha=True, **kwargs)

  def test_unarmed_ordinary_brake(self):
    self.run_civic(arm_only='unarmed')

  def test_unarmed_brake_the_panda_sees_first(self):
    self.run_civic(arm_only='unarmed', brake_race=True)

  def test_lkas_armed_recovery_lifecycle(self):
    self.run_civic(arm_only='armed')

  def test_lkas_armed_brake_the_panda_sees_first(self):
    self.run_civic(arm_only='armed', brake_race=True)
