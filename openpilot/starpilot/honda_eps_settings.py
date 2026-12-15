"""Honda angle-mode settings that carry across StarPilot 7.0's first start.

7.0's first start (state_migration.prepare_manager_start) archives every saved setting outside OPERATIONAL_KEYS and
starts fresh. The Honda EPS tuning below is kept instead: it is per-car calibration, not a StarPilot preference.
DisableSeatbeltCheck rides along: it is the driver's standing choice, and losing it silently would bring the check back.
Settings saved under vfn's older names are renamed first, as vfn's manager does, so they are not lost as unknown
keys.
"""
from pathlib import Path

# old name -> current name, as vfn's manager renamed them. The old names are the literal keys still saved on cars, so
# they stay spelled exactly as they were.
HONDA_EPS_KEY_RENAMES = {
  "NrdrLatAngleRateLimit": "HondaEpsAngleRateLimit",
  "NrdrMinSteerSpeed": "HondaMinSteerSpeed",
  "HondaClarityAngleMode": "HondaMepsAngleMode",   # 2026-11-28: the setting serves every angle-mode EPS, not only the Clarity
}

# Retired settings (2026-11-24): nothing reads them any more and no settings page showed them, so their saved files are
# deleted at start, under vfn's old names and their later names alike. The values they held were the defaults now
# fixed in code (torque output low-pass on, 0.07/0.05/0.01 s; PID trims 1/1/1, 0.2/1/0, 1/1/1; delta limiter off).
RETIRED_HONDA_EPS_KEYS = (
  "HondaTorqueLowPassFilter", "HondaLpfTauLowSpeed", "HondaLpfTauStandard", "HondaLpfTauHighway", "NrdrLatUseFirmwareVgr",
  "HondaTorqueOutputLowPassFilter", "HondaTorqueOutputLpfTauLowSpeed", "HondaTorqueOutputLpfTauStandard",
  "HondaTorqueOutputLpfTauHighway", "HondaEpsFirmwareVgr", "HondaClarityAngleCap3",
  "HondaSteerDeltaLimiter", "HondaSteerDeltaUp", "HondaSteerDeltaDown",
  *(f"Lat{gain}Scale{band}" for gain in "PIF" for band in ("LowSpeed", "Standard", "Highway")),
  # 2026-11-26: protocol v3 always yields through an override (no setting)
  "HondaClarityAngleHoldOverride", "HondaDriverOverrideThreshold", "NrdrDriverOverrideThreshold",
  # 2026-11-28: the modified-EPS torque steering stage is gone (angle mode only; the EPS owns the override law), and so are its
  # override / fade / torque-scale / assist settings and the PID trims' one-time reset flag
  "HondaOverrideStartTorque", "HondaOverrideEndTorque", "HondaOverrideFadeDownSecs", "HondaOverrideFadeUpSecs",
  "HondaOverrideTorqueScale", "HondaDriverAssistDuringOverride", "HondaAngleDefaultsReset",
  # 2026-12-03: reprojectd (the 3X -> virtual comma 4 camera path) and modeld's lateral-source param are gone. modeld wrote
  # ModelLateralSource on every drive, so an updated device still has its file; without this it is an unknown saved key
  "ReprojectRotation", "ReprojectSessionActive", "ModelLateralSource",
)

HONDA_EPS_PRESERVED_KEYS = frozenset({
  "HondaEpsAngleRateLimit", "HondaMinSteerSpeed", "HondaMepsAngleMode", "HondaAccordT2FAngleEps", "HondaSteerMethod",
  "DisableSeatbeltCheck",
})


def migrate_honda_eps_param_names(params) -> list[str]:
  """Move each old-name value to its current name unless that is already set, then remove the old file."""
  renamed = []
  for old_key, new_key in HONDA_EPS_KEY_RENAMES.items():
    old_path = Path(params.get_param_path(old_key))
    try:
      raw = old_path.read_bytes()
    except OSError:
      continue
    if raw and params.get(new_key) is None:
      try:
        params.put(new_key, params.cpp2python(new_key, raw), block=True)
        renamed.append(f"{old_key}->{new_key}")
      except (TypeError, ValueError, UnicodeError):
        pass
    try:
      old_path.unlink()
    except OSError:
      pass
  for key in RETIRED_HONDA_EPS_KEYS:
    try:
      Path(params.get_param_path(key)).unlink()
    except OSError:
      pass
  return renamed
