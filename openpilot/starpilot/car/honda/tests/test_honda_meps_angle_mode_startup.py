from opendbc.car import structs
from opendbc.car.honda.values import CAR, HondaFlags
from opendbc.car.honda.tests.test_modified_eps import eps, params
from opendbc.car.honda.tests.test_honda_meps_angle_mode import MODIFIED
from openpilot.starpilot.car.honda import honda_meps_angle_mode as startup

ANGLE_IMAGE = b'39990+TRW+A020\x00\x00'   # the Clarity's angle image: '+' in both separator slots


class Params:
  def __init__(self, value=None, error=None):
    self.value, self.error = value, error

  def get(self, key, return_default=False):
    assert return_default
    assert key == "HondaMepsAngleMode"
    if self.error:
      raise self.error
    return self.value


ANGLE = structs.CarParams.SteerControlType.angle


def angle(cp):
  return bool(cp.flags & HondaFlags.MEPS_ANGLE_MODE) and cp.steerControlType == ANGLE


def clarity(fw):
  cp = params(CAR.HONDA_CLARITY, [eps(fw)])
  cp.carFw = [eps(fw)]   # car_helpers sets it before the startup hook
  return cp


def test_setting_on_picks_angle_mode_on_the_clarity_angle_image():
  assert angle(startup.prepare(clarity(ANGLE_IMAGE), Params(True)))


def test_setting_off_keeps_torque():
  assert not angle(startup.prepare(clarity(ANGLE_IMAGE), Params(False)))


def test_unreadable_or_unknown_setting_uses_the_default_on():
  assert startup.DEFAULT is True
  assert angle(startup.prepare(clarity(ANGLE_IMAGE), Params(None)))
  assert angle(startup.prepare(clarity(ANGLE_IMAGE), Params(error=KeyError("unknown"))))


def test_stock_eps_clarity_is_never_switched():
  assert not angle(startup.prepare(clarity(b'39990-TRW-A020\x00\x00'), Params(True)))


def test_clarity_torque_ptm_image_keeps_torque_mode_whatever_the_setting_says():
  # the Clarity is like the rest of the fleet: only a '+' angle image runs angle mode, so the default "on" never puts a
  # torque PTM image (',') into it
  for value in (True, None):
    cp = startup.prepare(clarity(MODIFIED), Params(value))
    assert not angle(cp) and cp.flags & HondaFlags.EPS_MODIFIED


# --- 9th-gen Accord (T2F EPS): no CAN diagnostics, the angle image is declared (HondaAccordT2FAngleEps, default off) ---

class AccordParams:
  def __init__(self, angle=True, declared=None, error=None):
    self.values = {"HondaMepsAngleMode": angle, "HondaAccordT2FAngleEps": declared}
    self.error = error

  def get(self, key, return_default=False):
    assert return_default and key in self.values
    if self.error and key == "HondaAccordT2FAngleEps":
      raise self.error
    return self.values[key]


def accord():
  cp = params(CAR.HONDA_ACCORD_9G, [])
  cp.carFw = []           # the T2F EPS answers no query
  return cp


def test_accord_declared_runs_angle_mode():
  cp = startup.prepare(accord(), AccordParams(declared=True))
  assert angle(cp) and cp.flags & HondaFlags.EPS_DECLARED and cp.flags & HondaFlags.EPS_MODIFIED


def test_accord_undeclared_stays_torque_whatever_angle_mode_says():
  # Angle Mode defaults on: a stock 9th-gen Accord (nothing declared, the default) must keep torque steering
  for params_ in (AccordParams(declared=None), AccordParams(declared=False), AccordParams(error=KeyError("unknown"))):
    cp = startup.prepare(accord(), params_)
    assert not angle(cp) and not cp.flags & (HondaFlags.EPS_DECLARED | HondaFlags.EPS_MODIFIED)


def test_accord_declared_with_angle_mode_off_is_stock():
  cp = startup.prepare(accord(), AccordParams(angle=False, declared=True))
  assert not angle(cp) and not cp.flags & (HondaFlags.EPS_DECLARED | HondaFlags.EPS_MODIFIED)
