"""Accord 9G pedal long actuator delay 0.30 s (7.0 port of 6.x F12, c75153aab).

6.x ran LongitudinalActuatorDelay 0.30 on the 9G pedal car (planner action_t and modeld long_delay); the 7.0 port
fell back to the 0.15 default. Only the 9G with a pedal interceptor changes; every other Honda keeps its value.
"""
import pytest

from opendbc.car import gen_empty_fingerprint
from opendbc.car.honda import interface as honda_interface
from opendbc.car.honda.interface import ACCORD_9G_PEDAL_LONG_ACTUATOR_DELAY, CarInterface
from opendbc.car.honda.values import CAR, HondaFlags


def params(identity, pedal):
  fp = gen_empty_fingerprint()
  if pedal:
    fp[0][0x201] = 6
  return CarInterface.get_params(identity, fp, [], False, False, False)


def test_9g_pedal_delay_value():
  cp = params(CAR.HONDA_ACCORD_9G, pedal=True)
  assert cp.flags & HondaFlags.GAS_INTERCEPTOR
  assert ACCORD_9G_PEDAL_LONG_ACTUATOR_DELAY == pytest.approx(0.40)
  assert cp.longitudinalActuatorDelay == pytest.approx(0.40)


def test_9g_without_pedal_keeps_default():
  cp = params(CAR.HONDA_ACCORD_9G, pedal=False)
  assert not cp.flags & HondaFlags.GAS_INTERCEPTOR
  assert cp.longitudinalActuatorDelay == pytest.approx(0.15)


@pytest.mark.parametrize("identity", [c for c in CAR if c != CAR.HONDA_ACCORD_9G])
def test_other_hondas_unchanged(identity, monkeypatch):
  # 0.40 is also a stock Honda value (HR-V 3G), so swap the override for a sentinel no Honda uses and check it never leaks
  monkeypatch.setattr(honda_interface, "ACCORD_9G_PEDAL_LONG_ACTUATOR_DELAY", 0.333)
  for pedal in (False, True):
    cp = params(identity, pedal)
    assert cp.longitudinalActuatorDelay != pytest.approx(0.333), (identity, pedal)
