import tempfile
import unittest
from pathlib import Path

from openpilot.common.params import Params
from openpilot.starpilot.honda_eps_settings import HONDA_EPS_KEY_RENAMES, HONDA_EPS_PRESERVED_KEYS, migrate_honda_eps_param_names
from openpilot.starpilot.state_migration import OPERATIONAL_KEYS, prepare_manager_start


class TestHondaEpsSettings(unittest.TestCase):
  def setUp(self):
    self.temporary = tempfile.TemporaryDirectory()
    self.addCleanup(self.temporary.cleanup)
    self.root = Path(self.temporary.name)
    self.params = Params(str(self.root / 'params'))
    self.storage = self.root / 'recovery'

  def write_raw(self, key, raw):
    path = Path(self.params.get_param_path(key))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)

  def test_registry_covers_the_renames(self):
    known = {k.decode() for k in self.params.all_keys()}
    self.assertTrue(HONDA_EPS_PRESERVED_KEYS <= known)
    self.assertTrue(set(HONDA_EPS_KEY_RENAMES.values()) <= HONDA_EPS_PRESERVED_KEYS)
    self.assertFalse(set(HONDA_EPS_KEY_RENAMES) & known)
    self.assertTrue(HONDA_EPS_PRESERVED_KEYS <= OPERATIONAL_KEYS)

  def test_old_names_move_to_the_current_ones(self):
    # the Clarity's values on route 0000038c, saved under vfn's pre-10-10 names
    self.write_raw("NrdrLatAngleRateLimit", b"219")
    self.write_raw("NrdrLatUseFirmwareVgr", b"1")
    self.write_raw("HondaLpfTauLowSpeed", b"0.07")
    # a current name already set wins over its old one
    self.params.put("HondaMinSteerSpeed", 6, block=True)
    self.write_raw("NrdrMinSteerSpeed", b"3")

    renamed = migrate_honda_eps_param_names(self.params)

    self.assertEqual(self.params.get("HondaEpsAngleRateLimit"), 219)
    self.assertEqual(self.params.get("HondaMinSteerSpeed"), 6)
    self.assertNotIn("NrdrMinSteerSpeed->HondaMinSteerSpeed", renamed)
    for old_key in HONDA_EPS_KEY_RENAMES:
      self.assertFalse(Path(self.params.get_param_path(old_key)).exists(), old_key)
    # retired settings: their files go, under vfn's old names and their later names alike
    for key in ("NrdrLatUseFirmwareVgr", "HondaLpfTauLowSpeed"):
      self.assertFalse(Path(self.params.get_param_path(key)).exists(), key)
    self.assertEqual(migrate_honda_eps_param_names(self.params), [])   # idempotent

  def test_clarity_angle_mode_setting_moves_to_the_generic_name_once(self):
    # 2026-11-28: HondaClarityAngleMode became HondaMepsAngleMode; a saved Off survives, an unset new key takes the old value
    self.write_raw("HondaClarityAngleMode", b"0")
    renamed = migrate_honda_eps_param_names(self.params)
    self.assertIn("HondaClarityAngleMode->HondaMepsAngleMode", renamed)
    self.assertFalse(self.params.get_bool("HondaMepsAngleMode"))
    self.assertFalse(Path(self.params.get_param_path("HondaClarityAngleMode")).exists())
    self.assertEqual(migrate_honda_eps_param_names(self.params), [])   # once
    # a value already saved under the new name wins over a stale old file
    self.params.put_bool("HondaMepsAngleMode", True, block=True)
    self.write_raw("HondaClarityAngleMode", b"0")
    migrate_honda_eps_param_names(self.params)
    self.assertTrue(self.params.get_bool("HondaMepsAngleMode"))

  def test_removed_override_settings_are_deleted(self):
    # 2026-11-28: the modified-EPS torque steering stage and its override / fade / torque-scale / assist settings are gone
    # (angle mode only; the EPS owns the override law). Their saved files, the single threshold they came from and the
    # one-time reset flag are deleted at start, not migrated.
    from openpilot.starpilot.honda_eps_settings import RETIRED_HONDA_EPS_KEYS
    gone = ("HondaOverrideStartTorque", "HondaOverrideEndTorque", "HondaOverrideFadeDownSecs", "HondaOverrideFadeUpSecs",
            "HondaOverrideTorqueScale", "HondaDriverAssistDuringOverride", "HondaAngleDefaultsReset",
            "HondaDriverOverrideThreshold", "NrdrDriverOverrideThreshold", "HondaClarityAngleHoldOverride")
    known = {k.decode() for k in self.params.all_keys()}
    for key in gone:
      self.assertIn(key, RETIRED_HONDA_EPS_KEYS)
      self.assertNotIn(key, known)          # no longer registered
      self.assertNotIn(key, HONDA_EPS_PRESERVED_KEYS)
      self.write_raw(key, b"1")
    self.assertEqual(migrate_honda_eps_param_names(self.params), [])
    for key in gone:
      self.assertFalse(Path(self.params.get_param_path(key)).exists(), key)

  def test_retired_settings_are_deleted(self):
    from openpilot.starpilot.honda_eps_settings import RETIRED_HONDA_EPS_KEYS
    for key in ("HondaSteerDeltaLimiter", "LatPScaleHighway", "HondaTorqueOutputLowPassFilter", "HondaEpsFirmwareVgr",
                "ModelLateralSource", "ReprojectRotation", "ReprojectSessionActive"):
      self.assertIn(key, RETIRED_HONDA_EPS_KEYS)
      self.write_raw(key, b"1")
    migrate_honda_eps_param_names(self.params)
    for key in RETIRED_HONDA_EPS_KEYS:
      self.assertFalse(Path(self.params.get_param_path(key)).exists(), key)

  def test_retired_keys_are_not_registered(self):
    # a retired name still in params_keys.h would have its saved value deleted at every start
    from openpilot.starpilot.honda_eps_settings import RETIRED_HONDA_EPS_KEYS
    known = {k.decode() for k in self.params.all_keys()}
    self.assertFalse(set(RETIRED_HONDA_EPS_KEYS) & known)

  def test_removed_key_with_an_outdated_car_cache_does_not_block_startup(self):
    # 2026-12-03: the settings migration handles a leftover file of a removed key, and it handles an outdated car cache,
    # but not both at once: it then refuses to start ("Settings require migration before startup"). An update that removes
    # a key and changes CarParams leaves a device in exactly that state, so removed keys are deleted first, in the order
    # manager_init runs these two steps.
    prepare_manager_start(self.params, self.storage)   # an already-initialized device
    self.params.put("HondaMinSteerSpeed", 4, block=True)
    leftover = ("ModelLateralSource", "ReprojectRotation", "ReprojectSessionActive")
    for key in leftover:
      self.write_raw(key, b"1")
    self.write_raw("CarParamsPersistent", b"historical incompatible")

    migrate_honda_eps_param_names(self.params)
    prepare_manager_start(self.params, self.storage, auto_migrate=True)

    for key in (*leftover, "CarParamsPersistent"):
      self.assertFalse(Path(self.params.get_param_path(key)).exists(), key)
    self.assertEqual(self.params.get("HondaMinSteerSpeed"), 4)

  def test_honda_eps_tuning_survives_7_0s_first_start(self):
    self.write_raw("NrdrLatAngleRateLimit", b"219")
    self.params.put("HondaMinSteerSpeed", 4, block=True)
    self.params.put_bool("AlwaysOnLateral", True, block=True)   # a StarPilot preference: 7.0 starts it fresh

    migrate_honda_eps_param_names(self.params)
    prepare_manager_start(self.params, self.storage, auto_migrate=True)

    self.assertEqual(self.params.get("HondaEpsAngleRateLimit"), 219)
    self.assertEqual(self.params.get("HondaMinSteerSpeed"), 4)
    self.assertFalse(self.params.get_bool("AlwaysOnLateral"))


if __name__ == "__main__":
  unittest.main()
