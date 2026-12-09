import tempfile
import unittest
from pathlib import Path

from opendbc.car.honda.modified_eps import ANGLE_RATE_LIMIT_MAX_DEG_S, DEFAULT_SETTINGS
from openpilot.common.params import Params
from openpilot.starpilot.car.honda.modified_eps import (REFRESH_NS, ModifiedEpsPreferences, dwell_limit_on, read_settings,
                                                        torque_unlock_on, unlock_lat_scale)


class TestModifiedEpsPreferences(unittest.TestCase):
  def setUp(self):
    self.temporary = tempfile.TemporaryDirectory()
    self.addCleanup(self.temporary.cleanup)
    self.params = Params(str(Path(self.temporary.name) / 'params'))

  def test_unset_reads_the_registry_defaults(self):
    # the Steering Angle Rate Limit default is the 170 deg/s ceiling itself
    self.assertEqual(read_settings(self.params), DEFAULT_SETTINGS)
    self.assertEqual(DEFAULT_SETTINGS.angle_rate_limit_deg_s, ANGLE_RATE_LIMIT_MAX_DEG_S)

  def test_saved_angle_rate_limit_is_clamped_to_the_eps_slew_limit(self):
    for saved, expected in ((1000, 170.0), (171, 170.0), (170, 170.0), (100, 100.0), (0, 0.0)):
      self.params.put("HondaEpsAngleRateLimit", saved, block=True)
      self.assertEqual(read_settings(self.params).angle_rate_limit_deg_s, expected, saved)

  def test_saved_values_are_read_and_clamped(self):
    self.params.put("HondaMinSteerSpeed", 0, block=True)
    self.params.put("HondaEpsAngleRateLimit", 5000, block=True)
    settings = read_settings(self.params)
    self.assertEqual(settings.min_steer_speed_mph, 0)
    self.assertEqual(settings.angle_rate_limit_deg_s, ANGLE_RATE_LIMIT_MAX_DEG_S)   # 5000 reads as the 170 deg/s ceiling
    self.assertEqual(set(settings.__dataclass_fields__), {"min_steer_speed_mph", "angle_rate_limit_deg_s", "dwell_limit",
                                                         "torque_unlock", "unlock_lat_scale"})   # no override settings

  def test_dwell_limit_flag_file(self):
    # T2F Accord dwell limit (opendbc meps/dwell_limit.py): on unless the flag file holds "0"; no Params key, no rebuild
    flag = str(Path(self.temporary.name) / 'HondaEpsDwellLimit')
    self.assertTrue(dwell_limit_on(flag))                            # absent: on
    for content, expected in (('0', False), ('0\n', False), ('1', True), ('', True), ('off', True)):
      Path(flag).write_text(content)
      self.assertEqual(dwell_limit_on(flag), expected, content)
      self.assertEqual(read_settings(self.params, flag).dwell_limit, expected, content)

  def test_torque_unlock_flag_file_defaults_off(self):
    # T2F Accord EPS torque unlock (opendbc meps/torque_unlock.py): OFF unless the flag file holds exactly "1"
    flag = str(Path(self.temporary.name) / 'HondaEpsTorqueUnlock')
    self.assertFalse(torque_unlock_on(flag))                         # absent: off
    self.assertFalse(DEFAULT_SETTINGS.torque_unlock)
    for content, expected in (('1', True), ('1\n', True), (' 1 ', True), ('0', False), ('', False), ('on', False),
                              ('true', False), ('11', False)):
      Path(flag).write_text(content)
      self.assertEqual(torque_unlock_on(flag), expected, content)
      self.assertEqual(read_settings(self.params, unlock_flag=flag).torque_unlock, expected, content)
    Path(flag).unlink()
    Path(flag).mkdir()                                               # unreadable (a directory): off
    self.assertFalse(torque_unlock_on(flag))
    Path(flag).rmdir()
    Path(flag).write_bytes(b'\xff\xfe')                              # not text: off
    self.assertFalse(torque_unlock_on(flag))

  def test_unlock_lat_scale_file(self):
    path = str(Path(self.temporary.name) / 'HondaEpsUnlockLatScale')
    self.assertEqual(unlock_lat_scale(path), 1.0)                    # absent: 1.0
    for content, expected in (('0.5', 0.5), ('1', 1.0), ('2.5', 1.0), ('0.167\n', 0.167), ('0', None), ('-0.5', None),
                              ('0.01', 0.1), ('nan', None), ('inf', None), ('', None), ('half', None)):
      Path(path).write_text(content)
      self.assertEqual(unlock_lat_scale(path), expected, content)
      self.assertEqual(read_settings(self.params, scale_flag=path).unlock_lat_scale, expected, content)
    Path(path).unlink()
    Path(path).mkdir()
    self.assertIsNone(unlock_lat_scale(path))                        # unreadable: invalid (unlock stays off)

  def test_refreshes_once_a_second(self):
    now = [0]
    preferences = ModifiedEpsPreferences(self.params, clock=lambda: now[0])
    self.params.put("HondaMinSteerSpeed", 7, block=True)
    now[0] = REFRESH_NS - 1
    self.assertEqual(preferences.current().min_steer_speed_mph, 1)
    now[0] = REFRESH_NS
    self.assertEqual(preferences.current().min_steer_speed_mph, 7)


if __name__ == "__main__":
  unittest.main()
