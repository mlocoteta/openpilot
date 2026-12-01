"""Honda LAT-only with stock ACC off: one late frame is not a controls mismatch (real FW/parser/Card/Controls/native).

chooey's CR-V, route 0000005e--8e1710e613: cruiseDisabled is a USER_DISABLE event on every frame of this mode, and
pedalPressed on every frame the brake is held. Both stale-source graces refused any USER_DISABLE, so a single late
carState (segment 89, gas held) or a single late SelfdriveD step (segment 80, brake held) became TAKE CONTROL
IMMEDIATELY and Card cleared the AOL latch.
"""
from opendbc.car.honda.values import CAR
from openpilot.starpilot.aol.tests import test_honda_recovery_lifecycle as lifecycle


class TestHondaStaleLateralOnly(lifecycle.TestHondaCurrentCaller):
  def crv(self, **kwargs):
    self.run_current_caller(candidate=CAR.HONDA_CRV_5G, word=1, cancel=True, **kwargs)

  # carState 40 ms late, 100 ms / 200 ms / 30 ms after the LAT-only owner was established.
  def test_late_car_state_cruise_off(self):
    self.crv(stale_grace_tick=60)

  def test_late_car_state_cruise_off_old_baseline(self):
    self.crv(stale_grace_tick=70)

  def test_late_car_state_after_recovery(self):
    self.crv(stale_grace_tick=135)

  def test_late_car_state_gas_held(self):   # segment 89
    self.crv(held_pedal='gas', stale_grace_tick=70)

  def test_late_car_state_brake_held(self):
    self.crv(held_pedal='brake', stale_grace_tick=70)

  # Past 100 ms the pause is still announced, pedal or not.
  def test_long_stale_car_state_gas_held_still_alerts(self):
    self.crv(held_pedal='gas', stale_grace_tick=62, stale_len=12)

  def test_long_stale_car_state_brake_held_still_alerts(self):
    self.crv(held_pedal='brake', stale_grace_tick=62, stale_len=12)

  # SelfdriveD alone 40 ms late with a fresh carState waiting.
  def test_late_selfdrived_cruise_off(self):
    self.crv(sd_stall_tick=70)

  def test_late_selfdrived_brake_held(self):   # segment 80
    self.crv(held_pedal='brake', sd_stall_tick=70)

  def test_late_selfdrived_gas_held(self):
    self.crv(held_pedal='gas', sd_stall_tick=70)

  def test_late_selfdrived_cruise_engaged(self):
    self.crv(sd_stall_tick=40)

  # The pedal held through the whole LAT-only stretch, no late frame: unchanged.
  def test_gas_held_no_late_frame(self):
    self.crv(held_pedal='gas')

  def test_brake_held_no_late_frame(self):
    self.crv(held_pedal='brake')
