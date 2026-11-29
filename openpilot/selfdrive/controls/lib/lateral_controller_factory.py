"""The production lateral-controller selection, shared with independent replay."""

from opendbc.car import structs
from openpilot.selfdrive.controls.lib.latcontrol_angle import LatControlAngle
from openpilot.selfdrive.controls.lib.latcontrol_curvature import LatControlCurvature
from openpilot.selfdrive.controls.lib.latcontrol_pid import LatControlPID
from openpilot.selfdrive.controls.lib.latcontrol_torque import LatControlTorque


def create_lateral_controller(cp, ci, dt, *, mode, turn_assist=False):
  if cp.steerControlType == structs.CarParams.SteerControlType.angle:
    # every angle car, the Honda angle-mode EPS included: it steers in the 0x6A2 raw (rack-linear) angle, so the plain
    # vehicle model with paramsd's ratio is its geometry (opendbc car/honda/meps/linear_angle.py)
    return LatControlAngle(cp, ci, dt)
  if cp.steerControlType == structs.CarParams.SteerControlType.curvature:
    return LatControlCurvature(cp, ci, dt)
  # every PID car, the stock-EPS Hondas included (the HondaEPS controller and the modified-EPS PID are gone), keeps 7.0's stock one
  if cp.lateralTuning.which() == 'pid':
    return LatControlPID(cp, ci, dt)
  if cp.lateralTuning.which() == 'torque':
    return LatControlTorque(cp, ci, dt, controller_mode=mode, turn_assist=turn_assist)
  raise ValueError('No lateral controller for CarParams')
