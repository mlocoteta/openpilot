"""Honda angle mode keeps vfn's 0.1 s model-curvature smoothing (honda_angle_timing); torque mode (stock EPS) takes the default."""
from opendbc.car.honda.honda_meps_angle_mode import apply_angle_mode
from opendbc.car.honda.tests.test_modified_eps import eps, params
from opendbc.car.honda.values import CAR
from openpilot.selfdrive.controls.lib.honda_angle_timing import LAT_SMOOTH_SECONDS, lateral_smooth_seconds

PTM = b'39990-TRW,A020\x00\x00'


def clarity(angle):
  cp = apply_angle_mode(params(CAR.HONDA_CLARITY, [eps(PTM)]), angle)
  cp.carFw = [eps(PTM)]
  return cp


def test_torque_mode_takes_the_default_smoothing():
  assert lateral_smooth_seconds(clarity(False), 0.0) == 0.0


def test_angle_mode_keeps_the_vfn_smoothing():
  assert lateral_smooth_seconds(clarity(True), 0.0) == LAT_SMOOTH_SECONDS == 0.1
