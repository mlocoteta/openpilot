from opendbc.car import structs
from opendbc.car.honda.angle_profiles import angle_param_mask, angle_profile, safety_param_bits
from opendbc.car.honda.cluster_profile import ALT_BRAKE_CLUSTER_WORD, CLUSTER_WORD, cluster_supported, cluster_word
from opendbc.car.honda.values import CAR, HondaFlags, HondaSafetyFlags

CLASSIC_BOSCH = frozenset((CAR.HONDA_NBOX_2G, CAR.HONDA_ACCORD, CAR.HONDA_CIVIC_BOSCH,
  CAR.HONDA_CIVIC_BOSCH_DIESEL, CAR.HONDA_CRV_5G, CAR.HONDA_CRV_HYBRID, CAR.ACURA_RDX_3G,
  CAR.HONDA_INSIGHT, CAR.HONDA_E, CAR.HONDA_E_ADVANCE))
RADARLESS = frozenset((CAR.HONDA_CIVIC_2022, CAR.HONDA_HRV_3G, CAR.HONDA_CITY_7G,
  CAR.HONDA_PRELUDE_6G, CAR.HONDA_FIT_4G, CAR.ACURA_INTEGRA, CAR.ACURA_ADX))
NIDEC = frozenset((
  CAR.ACURA_ILX,
  CAR.HONDA_CRV,
  CAR.HONDA_CRV_EU,
  CAR.HONDA_CRV_SA,
  CAR.HONDA_FIT,
  CAR.HONDA_FREED,
  CAR.HONDA_HRV,
  CAR.HONDA_CLARITY,
  CAR.HONDA_ODYSSEY,
  CAR.HONDA_ODYSSEY_TWN,
  CAR.ACURA_RDX,
  CAR.HONDA_PILOT,
  CAR.HONDA_RIDGELINE,
  CAR.HONDA_CIVIC,
  CAR.HONDA_ACCORD_9G,
  CAR.ACURA_MDX_3G,
  CAR.ACURA_MDX_3G_MMR,
  CAR.ACURA_TLX_1G,
))
CANFD_STOCK = frozenset((CAR.HONDA_CRV_6G, CAR.HONDA_PILOT_4G,
  CAR.HONDA_PASSPORT_4G, CAR.ACURA_MDX_4G_MMR, CAR.ACURA_TLX_2G_MMR))
ALT_RADAR_STOCK = frozenset((CAR.ACURA_RDX_3G_MMR, CAR.HONDA_ODYSSEY_5G_MMR,
  CAR.ACURA_TLX_2G, CAR.ACURA_MDX_4G))
BOSCH_WORDS = frozenset((CLUSTER_WORD, ALT_BRAKE_CLUSTER_WORD, 0, 1, 8, 9, 10, 11, 16, 17, 80, 81, 512, 513, 1058, 1059, 1570, 1571, 2082, 2083, 2211))
# 33316 = 548 | TORQUE_INTERCEPTOR: the 9G Torque Interceptor car on the pedal AOL word (F05, honda_ti.h)
NIDEC_TI_AOL_WORD = 548 | int(HondaSafetyFlags.TORQUE_INTERCEPTOR)
NIDEC_WORDS = frozenset((0, 4, 260, 544, 548, 804, NIDEC_TI_AOL_WORD))
NIDEC_ANGLE_BIT = int(HondaSafetyFlags.MEPS_ANGLE)
_TI_BIT = int(HondaSafetyFlags.TORQUE_INTERCEPTOR)
# Bosch angle mode is always a profile (angle_profiles.py): the angle bit plus the profile (bits 15:13, and bit 8 with the
# angle bit: angle_param_mask). Panda (honda.h) compares the Bosch word with them masked out, so AOL qualifies as it would
# in torque mode.
MANUAL_SELECTION_PORTS = CLASSIC_BOSCH | NIDEC | RADARLESS | CANFD_STOCK | ALT_RADAR_STOCK | {CAR.HONDA_ACCORD_11G}

# qualified() runs several times per 100 Hz frame in card and selfdrived, so
# everything that depends only on this module is computed once, and its flag
# tests use plain ints: IntFlag operators cost microseconds each in Python.
_DETECTED = int(HondaFlags.BOSCH_EXT_HUD | HondaFlags.BOSCH_ALT_BRAKE | HondaFlags.HAS_BSM |
                HondaFlags.EPS_MODIFIED | HondaFlags.HYBRID | HondaFlags.GAS_INTERCEPTOR)
# Night Star port: the VGR bits name the exact EPS image's steering-ratio table; they are geometry only, never safety.
# HYBRID_ALT_BRAKEHOLD only says where a Nidec hybrid reports brake hold. EPS_ANGLE_LOOP_FW changes what the Accord's
# 0xE4 carries, not who may send it.
_DETECTED |= int(HondaFlags.VGR_CLARITY_TRW_A020 | HondaFlags.VGR_CIVIC_TBA_C020 | HondaFlags.VGR_INSIGHT_TXM_A040 |
                 HondaFlags.VGR_CRV_TLA_A040 | HondaFlags.VGR_CIVIC_TBA_C120 | HondaFlags.VGR_RDX_TJB_A220 |
                 HondaFlags.VGR_RIDGELINE_T6Z_A110 | HondaFlags.VGR_ODYSSEY_THR_A020 |
                 HondaFlags.HYBRID_ALT_BRAKEHOLD | HondaFlags.EPS_ANGLE_LOOP_FW | HondaFlags.EPS_DECLARED)
# MEPS_ANGLE_MODE only says what bytes 0-1 of 0xE4 mean to the angle-mode EPS build; it adds panda's angle rule
# (safety bit MEPS_ANGLE, which only tightens 0xE4) and keeps AOL like every other modified-EPS Clarity. The Nidec
# word below is compared with that bit masked out, and the bit must be set exactly when the flag is.
_DETECTED |= int(HondaFlags.MEPS_ANGLE_MODE)
_ALLOWED_FLAGS = {str(car): int(car.config.flags) | _DETECTED
                  for car in CLASSIC_BOSCH | NIDEC | RADARLESS | CANFD_STOCK | ALT_RADAR_STOCK | {CAR.HONDA_ACCORD_11G}}
_BOSCH, _BOSCH_RADARLESS, _BOSCH_ALT_BRAKE = int(HondaFlags.BOSCH), int(HondaFlags.BOSCH_RADARLESS), int(HondaFlags.BOSCH_ALT_BRAKE)
_NIDEC, _NIDEC_ALT_SCM_MESSAGES = int(HondaFlags.NIDEC), int(HondaFlags.NIDEC_ALT_SCM_MESSAGES)
_UNSUPPORTED = int(HondaFlags.BOSCH_ALT_RADAR)
_FIXED = structs.CarParams.FingerprintSource.fixed
_TRANSMISSIONS = (structs.CarParams.TransmissionType.automatic, structs.CarParams.TransmissionType.cvt)
_HONDA_NIDEC, _HONDA_BOSCH = structs.CarParams.SafetyModel.hondaNidec, structs.CarParams.SafetyModel.hondaBosch


def _bosch_param(cp, flags, param, expected) -> bool:
  """The Bosch word equals expected with the angle bits masked out, and the angle bits are exactly the car's profile in
  angle mode (none otherwise)."""
  angle_bits = 0
  if flags & int(HondaFlags.MEPS_ANGLE_MODE):
    profile = angle_profile(cp)
    if profile is None:
      return False
    angle_bits = NIDEC_ANGLE_BIT | safety_param_bits(profile)
  return (param & ~angle_param_mask(param)) == expected and (param & angle_param_mask(param)) == angle_bits


def qualified(cp, *, marked_only=False):
  if (cp.brand != 'honda' or cp.passive or cp.notCar or cp.dashcamOnly or len(cp.safetyConfigs) not in (1, 2) or
      (len(cp.safetyConfigs) == 2 and not (cp.carFingerprint in CANFD_STOCK and
       cp.safetyConfigs[0].safetyModel == structs.CarParams.SafetyModel.noOutput and cp.safetyConfigs[0].safetyParam == 0)) or
      (cp.fingerprintSource == _FIXED and cp.carFingerprint not in MANUAL_SELECTION_PORTS) or cp.transmissionType not in _TRANSMISSIONS or
      cp.alternativeExperience not in ((32,) if marked_only else (0, 32))):
    return False
  safety = cp.safetyConfigs[-1]
  fingerprint = str(cp.carFingerprint)
  allowed = _ALLOWED_FLAGS.get(fingerprint)
  if allowed is None:
    return False
  flags = int(cp.flags)
  if flags & ~allowed:
    return False
  if flags & int(HondaFlags.GAS_INTERCEPTOR) and fingerprint not in NIDEC:
    return False
  if fingerprint in ALT_RADAR_STOCK:
    expected = int(bool(flags & _BOSCH_ALT_BRAKE))
    if cp.openpilotLongitudinalControl:
      expected |= int(HondaSafetyFlags.BOSCH_LONG)
      if cp.alternativeExperience == 32:
        expected |= int(HondaSafetyFlags.ALT_RADAR_AOL | HondaSafetyFlags.AOL_BOSCH_LONG)
    if fingerprint == CAR.ACURA_MDX_4G and cp.alternativeExperience == 32:
      expected |= int(HondaSafetyFlags.STOCK_TJA)
    return (bool(flags & _BOSCH) and bool(flags & int(HondaFlags.BOSCH_ALT_RADAR)) and
            not bool(flags & int(HondaFlags.BOSCH_CANFD)) and bool(cp.pcmCruise) == (not cp.openpilotLongitudinalControl) and
            safety.safetyModel == _HONDA_BOSCH and _bosch_param(cp, flags, safety.safetyParam, expected))
  if flags & _UNSUPPORTED:
    return False
  if fingerprint == CAR.HONDA_ACCORD_11G:
    from opendbc.car.honda.accord_mvl_stock import qualified as qualified_mvl
    return qualified_mvl(cp)
  if fingerprint in CANFD_STOCK:
    expected = 16 | int(bool(flags & _BOSCH_ALT_BRAKE))
    return (bool(flags & _BOSCH) and bool(flags & int(HondaFlags.BOSCH_CANFD)) and
            cp.pcmCruise and not cp.openpilotLongitudinalControl and
            safety.safetyModel == _HONDA_BOSCH and _bosch_param(cp, flags, safety.safetyParam, expected))
  if flags & int(HondaFlags.BOSCH_CANFD):
    return False
  if fingerprint in NIDEC and flags & _NIDEC and not flags & _BOSCH:
    expected = 4 if flags & _NIDEC_ALT_SCM_MESSAGES else 0
    pedal = bool(flags & int(HondaFlags.GAS_INTERCEPTOR))
    if pedal:
      expected |= int(HondaSafetyFlags.GAS_INTERCEPTOR)
      if cp.alternativeExperience == 32:
        expected |= int(HondaSafetyFlags.NIDEC_PEDAL_AOL)
    if fingerprint == CAR.HONDA_ODYSSEY_TWN and cp.alternativeExperience == 32:
      expected |= 256
    angle_bits = 0
    if flags & int(HondaFlags.MEPS_ANGLE_MODE):
      # the Clarity: the angle bit alone (profile 0); a Nidec profile car (the Fit): the angle bit plus its profile, which
      # panda masks out of the Nidec word as it does on Bosch (honda.h)
      profile = angle_profile(cp)
      angle_bits = NIDEC_ANGLE_BIT | (safety_param_bits(profile) if profile is not None else 0)
    # angle mode + pedal: panda installs 7 RX checks + the AOL pair (honda_stock_aol.h, 9-entry workspace), so it
    # qualifies exactly as the pedal alone did (the owner's Clarity: 544 | 4096, alternativeExperience 32)
    # The 9G pedal car may carry the TI bit (torque_interceptor.py, never with the angle bit); with it the panda accepts
    # AOL only on the exact word 548|TI (honda_ti_stock_aol_param), so allow only that combination.
    param = safety.safetyParam
    if not param & NIDEC_ANGLE_BIT and param & _TI_BIT:
      if not (fingerprint == CAR.HONDA_ACCORD_9G and pedal and flags & _NIDEC_ALT_SCM_MESSAGES):
        return False
      param &= ~_TI_BIT
    return (bool(cp.pcmCruise) == (not pedal) and cp.openpilotLongitudinalControl and
            safety.safetyModel == _HONDA_NIDEC and (param & ~angle_param_mask(param)) == expected and
            (param & angle_param_mask(param)) == angle_bits)
  if fingerprint in CLASSIC_BOSCH and flags & _BOSCH and not flags & _BOSCH_RADARLESS:
    expected = int(bool(flags & _BOSCH_ALT_BRAKE))
    if cp.openpilotLongitudinalControl:
      expected |= int(HondaSafetyFlags.BOSCH_LONG)
      if fingerprint == CAR.ACURA_RDX_3G:
        expected |= int(HondaSafetyFlags.RDX_HIGH_GAS)
      if cp.alternativeExperience == 32:
        expected |= int(HondaSafetyFlags.CLASSIC_LONG_AOL | HondaSafetyFlags.AOL_BOSCH_LONG)
    return (bool(cp.pcmCruise) == (not cp.openpilotLongitudinalControl) and
            safety.safetyModel == _HONDA_BOSCH and _bosch_param(cp, flags, safety.safetyParam, expected))
  if fingerprint in RADARLESS and flags & _BOSCH_RADARLESS:
    expected = 8 | int(bool(flags & _BOSCH_ALT_BRAKE)) | (2 if cp.openpilotLongitudinalControl else 0)
    if safety.safetyParam in (CLUSTER_WORD, ALT_BRAKE_CLUSTER_WORD) and cluster_supported(cp):
      expected = cluster_word(cp)
    return (bool(cp.pcmCruise) == (not cp.openpilotLongitudinalControl) and
            safety.safetyModel == _HONDA_BOSCH and _bosch_param(cp, flags, safety.safetyParam, expected))
  return False


def temporary_restriction(cp, state):
  return bool(state is not None and qualified(cp, marked_only=True) and _state_restricted(state))


def qualified_temporary_restriction(_cp, state):
  """temporary_restriction() for a CP the caller already proved qualified(cp, marked_only=True).
  card resolves that once per drive; re-running qualified() here cost it every 100 Hz frame."""
  return bool(state is not None and _state_restricted(state))


_DRIVE_GEARS = (structs.CarState.GearShifter.drive, structs.CarState.GearShifter.sport,
                structs.CarState.GearShifter.low, structs.CarState.GearShifter.brake)


def _state_restricted(state):
  # The driver steering counts too: a hard takeover raises the EPS's temporary fault (STEER_STATUS 2 at ~3000 torque),
  # which flickers clear while the driver still holds the wheel and openpilot is not yet re-requesting lateral. Without
  # this, native_observation read that gap as a lost grant and cleared the latch, so lateral waited for an LKAS press
  # after every hard takeover (Clarity 00000039--a3fe07ccbe 488.6 s, 0000003a--1bf485aec1 446.0 s); 6.x resumed alone.
  return (state.canValid and not state.canTimeout and not state.steerFaultPermanent and
          (state.gearShifter not in _DRIVE_GEARS or state.steerFaultTemporary or state.steeringPressed))


def native_observation(native, *, latched, panda_ready, restricted, now_ns, pending_since_ns,
                       previously_acknowledged=False, host_requested_lateral=False):
  lost = not panda_ready or native is None
  if not latched or lost or restricted:
    return 0, lost, False
  if native.requestedLateral and native.lateralAllowed:
    return 0, False, False
  if (previously_acknowledged and host_requested_lateral and
      not native.requestedLateral and not native.lateralAllowed):
    # A current host request lost an established grant, not a cold handshake.
    return 0, False, True
  pending_since_ns = pending_since_ns or now_ns
  return pending_since_ns, False, now_ns - pending_since_ns >= 200_000_000
