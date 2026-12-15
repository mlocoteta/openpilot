import tempfile
import unittest
from pathlib import Path

from opendbc.car.honda.modified_eps import ANGLE_RATE_LIMIT_MAX_DEG_S, DEFAULT_SETTINGS
from openpilot.common.params import Params
from openpilot.starpilot.car.honda.modified_eps import (REFRESH_NS, ModifiedEpsPreferences, boost_b_armed, boost_b_max_angle,
                                                        boost_lever, boost_max_angle, boost_max_speed, cmd_lowpass_hz, cmd_lowpass_on, mult_min_speed,
                                                        dwell_limit_on, read_settings, mult_lat_scale, torque_mult_code)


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
                                                         "dwell_stall_aware", "dwell_stall_rate", "stall_guard",
                                                         "stall_guard_fire_s", "fast_engage",
                                                         "torque_mult_code", "mult_lat_scale", "cmd_lowpass",
                                                         "cmd_lowpass_hz", "mult_min_speed", "boost_lever",
                                                         "boost_max_speed", "boost_max_angle", "boost_b_armed",
                                                         "boost_b_max_angle", "tele_mode", "tele_source",
                                                         "tele_next", "stuck_backoff", "arm_drop",
                                                         "zero_speed"})   # no override settings (V15 fork: stuck/arm/zero)

  def test_boost_files(self):
    # EPS V13 boost (opendbc meps/boost.py): off unless the lever file holds 1-3; 8 m/s, 40 deg (V13-BOOST spec), B 30 deg, B unarmed
    d = Path(self.temporary.name)
    lever, speed, angle, arm, bang = (str(d / n) for n in ("HondaEpsBoost", "HondaEpsBoostMaxSpeed", "HondaEpsBoostMaxAngle",
                                                          "HondaEpsBoostLeverBArmed", "HondaEpsBoostLeverBMaxAngle"))
    # boost_max_angle default 175 deg since 2026-12-14 (meps/boost.py DEFAULT_MAX_ANGLE; 40 for the first V13-BOOST test)
    self.assertEqual((boost_lever(lever), boost_max_speed(speed), boost_max_angle(angle)), (0, 8.0, 175.0))
    self.assertEqual((boost_b_armed(arm), boost_b_max_angle(bang)), (False, 30.0))
    for content, expected in (("1\n", True), ("0", False), ("yes", False)):
      Path(arm).write_text(content)
      self.assertEqual(boost_b_armed(arm), expected, content)
    Path(bang).write_text("60")
    self.assertEqual(boost_b_max_angle(bang), 45.0)
    for content, expected in (("1\n", 1), ("2", 2), ("3", 3), ("0", 0), ("4", 0), ("on", 0)):
      Path(lever).write_text(content)
      self.assertEqual(boost_lever(lever), expected, content)
    Path(speed).write_text("6.5")
    Path(angle).write_text("400")
    self.assertEqual((boost_max_speed(speed), boost_max_angle(angle)), (6.5, 180.0))
    s = read_settings(self.params, boost_flag=lever, boost_speed_flag=speed, boost_angle_flag=angle, boost_arm_flag=arm,
                      boost_b_angle_flag=bang)
    self.assertEqual((s.boost_lever, s.boost_max_speed, s.boost_max_angle, s.boost_b_armed, s.boost_b_max_angle),
                     (0, 6.5, 180.0, False, 45.0))

  def test_mult_min_speed_file(self):
    # torque multiplier speed gate (opendbc meps/torque_mult.py): absent / invalid = 6 m/s, 0 = no gate
    flag = str(Path(self.temporary.name) / 'HondaEpsMultMinSpeed')
    self.assertEqual(mult_min_speed(flag), 6.0)
    self.assertEqual(read_settings(self.params, min_speed_flag=flag).mult_min_speed, 6.0)
    for content, expected in (('7', 7.0), ('5.5\n', 5.5), ('0', 0.0), ('99', 30.0), ('x', 6.0), ('nan', 6.0), ('-2', 6.0), ('', 6.0)):
      Path(flag).write_text(content)
      self.assertEqual(mult_min_speed(flag), expected, content)
      self.assertEqual(read_settings(self.params, min_speed_flag=flag).mult_min_speed, expected, content)

  def test_cmd_lowpass_files(self):
    # T2F Accord steering command low-pass (opendbc meps/cmd_lowpass.py): on unless the kill switch holds "0"; cutoff file
    flag = str(Path(self.temporary.name) / 'HondaEpsCmdLowpass')
    hz = str(Path(self.temporary.name) / 'HondaEpsCmdLowpassHz')
    self.assertTrue(cmd_lowpass_on(flag))                            # absent: on
    self.assertEqual(cmd_lowpass_hz(hz), 4.0)                        # absent: 4 Hz
    for content, expected in (('0', False), ('0\n', False), ('1', True), ('', True), ('off', True)):
      Path(flag).write_text(content)
      self.assertEqual(cmd_lowpass_on(flag), expected, content)
      self.assertEqual(read_settings(self.params, lowpass_flag=flag).cmd_lowpass, expected, content)
    for content, expected in (('3', 3.0), ('2.5\n', 2.5), ('0.1', 1.0), ('99', 10.0), ('x', 4.0), ('nan', 4.0), ('-1', 4.0)):
      Path(hz).write_text(content)
      self.assertEqual(cmd_lowpass_hz(hz), expected, content)
      self.assertEqual(read_settings(self.params, lowpass_hz_flag=hz).cmd_lowpass_hz, expected, content)
    Path(flag).unlink()
    Path(flag).mkdir()                                               # unreadable: stays on
    self.assertTrue(cmd_lowpass_on(flag))

  def test_dwell_limit_flag_file(self):
    # T2F Accord dwell limit (opendbc meps/dwell_limit.py): on unless the flag file holds "0"; no Params key, no rebuild
    flag = str(Path(self.temporary.name) / 'HondaEpsDwellLimit')
    self.assertTrue(dwell_limit_on(flag))                            # absent: on
    for content, expected in (('0', False), ('0\n', False), ('1', True), ('', True), ('off', True)):
      Path(flag).write_text(content)
      self.assertEqual(dwell_limit_on(flag), expected, content)
      self.assertEqual(read_settings(self.params, flag).dwell_limit, expected, content)

  def test_torque_mult_flag_file(self):
    # T2F Accord EPS torque multiplier (opendbc meps/torque_mult.py): absent = None (0xE4 byte 3 stays 0x00)
    flag = str(Path(self.temporary.name) / 'HondaEpsTorqueMult')
    self.assertIsNone(torque_mult_code(flag))
    self.assertIsNone(DEFAULT_SETTINGS.torque_mult_code)
    self.assertIsNone(read_settings(self.params, mult_flag=flag).torque_mult_code)
    for content, expected in (('0', 0), ('3', 3), ('7\n', 7), (' 5 ', 5), ('8', 0), ('-1', 0), ('', 0), ('2x', 0),
                              ('33', 0), ('1.0', 0)):
      Path(flag).write_text(content)
      self.assertEqual(torque_mult_code(flag), expected, content)
      self.assertEqual(read_settings(self.params, mult_flag=flag).torque_mult_code, expected, content)
    Path(flag).unlink()
    Path(flag).mkdir()                                               # present but unreadable: code 0 (1x)
    self.assertEqual(torque_mult_code(flag), 0)
    Path(flag).rmdir()
    Path(flag).write_bytes(b'\xff\xfe')                              # not text: code 0
    self.assertEqual(torque_mult_code(flag), 0)

  def test_mult_lat_scale_file(self):
    path = str(Path(self.temporary.name) / 'HondaEpsMultLatScale')
    self.assertEqual(mult_lat_scale(path), 1.0)                      # absent: 1.0
    for content, expected in (('0.5', 0.5), ('1', 1.0), ('2.5', 1.0), ('0.167\n', 0.167), ('0', None), ('-0.5', None),
                              ('0.01', 0.1), ('nan', None), ('inf', None), ('', None), ('half', None)):
      Path(path).write_text(content)
      self.assertEqual(mult_lat_scale(path), expected, content)
      self.assertEqual(read_settings(self.params, scale_flag=path).mult_lat_scale, expected, content)
    Path(path).unlink()
    Path(path).mkdir()
    self.assertIsNone(mult_lat_scale(path))                          # unreadable: invalid (holds 1x)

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
