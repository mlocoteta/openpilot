"""7V2 branch test switch.

On this branch every HONDA_ACCORD_9G CarParams is the SSV2 board car (opendbc/car/honda/values.py
ACCORD_9G_SERIAL_STEERING_V2). The accord-7.0 series below it still carries the Torque Interceptor, SSV3 and
TI-car pedal code, unreachable for the 9G here. These base suites test that dormant code with a 9G, so they run
with the switch off; everything else (including test_honda_ssv2.py in opendbc car and safety tests) runs with
the branch default.
"""
import pytest

ACCORD_SERIES_SUITES = frozenset((
  # opendbc car/honda/tests
  "test_accord_9g_brake_scale.py", "test_cruise_brake_deadband.py", "test_manual_honda_port_aol.py",
  "test_nidec_interceptor.py", "test_nidec_pedal_aol_parity.py", "test_ssv3.py", "test_ssv3_steer_max.py",
  "test_ssv3_tune.py", "test_ssv3_windup.py", "test_ssv3_windup_fw4.py", "test_ssv3_blend_probe.py",
  "test_steering_board.py", "test_stock_aol.py", "test_stock_aol_restriction_fast.py", "test_torque_interceptor.py",
  "test_torque_interceptor_aol.py", "test_torque_interceptor_guards.py",
  # opendbc safety/tests (builds 9G CarParams for its packed-parser check)
  "test_honda_nidec_six.py",
  # openpilot
  "test_latcontrol_torque_ti.py", "test_honda_ti_aol.py", "test_board_switch.py", "test_ti_button_default.py",
  "test_hud_steering_board.py", "test_vehicle_preferences_ti.py",
))


@pytest.fixture(autouse=True)
def _accord_9g_board(request, monkeypatch):
  if request.node.path.name in ACCORD_SERIES_SUITES:
    try:
      from opendbc.car.honda import values
    except ImportError:
      yield
      return
    monkeypatch.setattr(values, "ACCORD_9G_SERIAL_STEERING_V2", False)
  yield
