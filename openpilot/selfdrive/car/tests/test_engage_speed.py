from types import SimpleNamespace

from openpilot.common.constants import CV
from openpilot.common.params import Params, UnknownKeyName
from openpilot.selfdrive.car.cruise import (E2E_ENGAGE_SPEED_KPH, ENGAGE_66_KEY, SET_SPEED_ASSIST_KEY, VCruiseHelper,
                                            engage_initial_speed, engage_keeps_speed, read_engage_66, read_set_speed_assist)
from opendbc.car.structs import car


def test_only_stock_planner_experimental_gets_66_mph():
  assert engage_initial_speed(40, True, True) == E2E_ENGAGE_SPEED_KPH
  assert engage_initial_speed(40, False, True) == 40  # Chill keeps the saved speed
  assert engage_initial_speed(40, True, False) == 40  # StarPilot planner keeps the saved speed
  assert round(E2E_ENGAGE_SPEED_KPH * CV.KPH_TO_MPH) == 66


def _engage(v_ego_mph, initial_speed, keep_speed=False):
  helper = VCruiseHelper(car.CarParams(pcmCruise=False, openpilotLongitudinalControl=True))
  cs = SimpleNamespace(vEgo=v_ego_mph * CV.MPH_TO_MS, buttonEvents=[])
  helper.initialize_v_cruise(cs, True, resume=False, initial_speed=initial_speed, keep_speed=keep_speed)
  return helper.v_cruise_kph * CV.KPH_TO_MPH


def test_engage_sets_66_or_current_speed_if_faster():
  assert round(_engage(30, E2E_ENGAGE_SPEED_KPH)) == 66
  assert round(_engage(75, E2E_ENGAGE_SPEED_KPH)) == 75
  assert round(_engage(30, 40)) == 30  # Chill: engage speed


def test_only_stock_planner_chill_keeps_speed():
  assert engage_keeps_speed(False, True)
  assert not engage_keeps_speed(True, True)  # Experimental: 66 mph rule
  assert not engage_keeps_speed(False, False)  # StarPilot planner unchanged


def test_chill_engage_below_25_mph_keeps_current_speed():
  assert round(_engage(13, 40, keep_speed=True)) == 13
  assert round(_engage(30, 40, keep_speed=True)) == 30
  assert round(_engage(13, 40)) == 25  # without it, the 40 kph floor applies
  assert round(_engage(2, 40, keep_speed=True)) == 25  # near standstill falls back to the saved speed



def test_engage_66_setting_off_uses_the_saved_speed():
  assert engage_initial_speed(40, True, True, engage_66=False) == 40
  assert engage_initial_speed(40, True, True, engage_66=True) == E2E_ENGAGE_SPEED_KPH
  assert round(_engage(30, engage_initial_speed(40, True, True, engage_66=False))) == 30


def test_read_engage_66_default_on_and_saved_off(tmp_path):
  params = Params(str(tmp_path))
  assert read_engage_66(params)  # unset: on, matching the params_keys.h default
  params.put_bool(ENGAGE_66_KEY, False, block=True)
  assert not read_engage_66(params)
  params.put_bool(ENGAGE_66_KEY, True, block=True)
  assert read_engage_66(params)


def test_read_engage_66_stays_on_with_a_params_library_that_lacks_the_key():
  class OldParams:
    def get(self, key, return_default=False):
      raise UnknownKeyName(key)
  assert read_engage_66(OldParams())


def test_set_speed_assist_replaces_the_66_mph_rule_with_set_and_resume():
  # Experimental on the stock planner: no 66 mph jump, the current speed is kept, even below the saved 25 mph.
  assert engage_initial_speed(40, True, True, engage_66=True, set_speed_assist=True) == 40
  assert engage_keeps_speed(True, True, set_speed_assist=True)
  for speed in (13, 30, 75):
    assert round(_engage(speed, engage_initial_speed(40, True, True, True, True),
                         keep_speed=engage_keeps_speed(True, True, True))) == speed
  # Chill and the StarPilot planner do not change with the setting.
  assert engage_keeps_speed(False, True, set_speed_assist=True)
  assert not engage_keeps_speed(True, False, set_speed_assist=True)
  assert not engage_keeps_speed(False, False, set_speed_assist=True)
  assert engage_initial_speed(40, True, False, True, True) == 40


def test_set_speed_assist_resume_returns_to_the_last_set_speed():
  helper = VCruiseHelper(car.CarParams(pcmCruise=False, openpilotLongitudinalControl=True))
  cs = SimpleNamespace(vEgo=45 * CV.MPH_TO_MS, buttonEvents=[])
  helper.initialize_v_cruise(cs, True, resume=False, initial_speed=40, keep_speed=True)
  assert round(helper.v_cruise_kph * CV.KPH_TO_MPH) == 45
  helper.v_cruise_kph_last = helper.v_cruise_kph
  cs.vEgo = 20 * CV.MPH_TO_MS
  helper.initialize_v_cruise(cs, True, resume=True, initial_speed=40, keep_speed=True)
  assert round(helper.v_cruise_kph * CV.KPH_TO_MPH) == 45


def test_read_set_speed_assist_default_off_and_saved_on(tmp_path):
  from openpilot.starpilot.longitudinal.set_speed_assist.controller import PARAM
  assert SET_SPEED_ASSIST_KEY == PARAM
  params = Params(str(tmp_path))
  assert not read_set_speed_assist(params)
  params.put_bool(SET_SPEED_ASSIST_KEY, True, block=True)
  assert read_set_speed_assist(params)

  class OldParams:
    def get(self, key, return_default=False):
      raise UnknownKeyName(key)
  assert not read_set_speed_assist(OldParams())
