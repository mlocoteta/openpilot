#!/usr/bin/env python3
from opendbc.car.pedal import supported_pedal_detected
import numpy as np
from opendbc.can.dbc import DBC as CANDBC
from opendbc.car import Bus, get_safety_config, structs, uds
from opendbc.car.common.conversions import Conversions as CV
from opendbc.car.disable_ecu import disable_ecu
from opendbc.car.honda.hondacan import CanBus
from opendbc.car.honda.values import CarControllerParams, HondaFlags, CAR, HondaSafetyFlags, MANUAL_TRANS_CARS, MODIFIED_EPS_FW, DBC, \
                                     is_accord_eps_angle_loop_fw
from opendbc.car.honda.steer_ratio import get_honda_vgr_profile, HONDA_VGR_PROFILE_FLAGS, ACCORD_ANGLE_LOOP_STEER_RATIO
from opendbc.car.honda.carcontroller import CarController
from opendbc.car.honda.accord_e4 import is_e4_eps_fw
from opendbc.car.honda.carstate import CarState
from opendbc.car.honda.radar_interface import RadarInterface
from opendbc.car.interfaces import CarInterfaceBase
from opendbc.car.lateral import MAX_LATERAL_ACCEL

TransmissionType = structs.CarParams.TransmissionType
RADARLESS_PORTS = frozenset((CAR.HONDA_FIT_4G, CAR.ACURA_INTEGRA, CAR.ACURA_ADX))
ACCORD_9G_PEDAL_LONG_ACTUATOR_DELAY = 0.30  # s, 6.x LongitudinalActuatorDelay on the 9G pedal car


class CarInterface(CarInterfaceBase):
  CarState = CarState
  CarController = CarController
  RadarInterface = RadarInterface

  DRIVABLE_GEARS = (structs.CarState.GearShifter.sport,)

  @staticmethod
  def get_pid_accel_limits(CP, current_speed, cruise_speed):
    if CP.flags & HondaFlags.BOSCH:
      return CarControllerParams.BOSCH_ACCEL_MIN, CarControllerParams.BOSCH_ACCEL_MAX
    elif CP.flags & HondaFlags.GAS_INTERCEPTOR:
      return CarControllerParams.NIDEC_ACCEL_MIN, CarControllerParams.NIDEC_ACCEL_MAX
    else:
      # NIDECs don't allow acceleration near cruise_speed,
      # so limit limits of pid to prevent windup
      ACCEL_MAX_VALS = [CarControllerParams.NIDEC_ACCEL_MAX, 0.2]
      ACCEL_MAX_BP = [cruise_speed - 2., cruise_speed - .2]
      return CarControllerParams.NIDEC_ACCEL_MIN, np.interp(current_speed, ACCEL_MAX_BP, ACCEL_MAX_VALS)

  @staticmethod
  def _get_params(ret: structs.CarParams, candidate, fingerprint, car_fw, alpha_long, is_release, docs) -> structs.CarParams:
    ret.brand = "honda"

    CAN = CanBus(ret, fingerprint)

    if ret.flags & HondaFlags.BOSCH:
      cfgs = [get_safety_config(structs.CarParams.SafetyModel.hondaBosch)]
      if ret.flags & HondaFlags.BOSCH_CANFD and CAN.pt >= 4:
        cfgs.insert(0, get_safety_config(structs.CarParams.SafetyModel.noOutput))
      ret.safetyConfigs = cfgs

      from opendbc.car.honda.bosch_a_radar import bosch_a_radar_platform
      ret.radarUnavailable = docs or not bosch_a_radar_platform(candidate)
      # Disable the radar and let openpilot control longitudinal
      # WARNING: THIS DISABLES AEB!
      # If Bosch radarless, this blocks ACC messages from the camera
      # TODO: get radar disable working on Bosch CANFD
      ret.alphaLongitudinalAvailable = not (ret.flags & HondaFlags.BOSCH_CANFD) and not (candidate in RADARLESS_PORTS and is_release)
      ret.openpilotLongitudinalControl = alpha_long and ret.alphaLongitudinalAvailable
      ret.pcmCruise = not ret.openpilotLongitudinalControl
    else:
      ret.safetyConfigs = [get_safety_config(structs.CarParams.SafetyModel.hondaNidec)]
      ret.openpilotLongitudinalControl = True

      ret.pcmCruise = True
      if supported_pedal_detected(fingerprint, CAN.pt, supported=CAN.pt == 0):
        ret.flags |= HondaFlags.GAS_INTERCEPTOR.value
        ret.safetyConfigs[-1].safetyParam |= HondaSafetyFlags.GAS_INTERCEPTOR.value
        ret.pcmCruise = False

    # BSI radars live on B-CAN; a body-harness gateway panda forwards them onto the radar bus as 29-bit IDs
    if candidate in (CAR.HONDA_CRV_5G, CAR.HONDA_ACCORD) and 0x12f8bfa7 in fingerprint[CAN.radar]:
      ret.flags |= HondaFlags.HAS_BSM.value
      ret.deprecated.enableBsm = True

    # Detect Bosch cars with new HUD msgs
    if any(0x33DA in f for f in fingerprint.values()):
      ret.flags |= HondaFlags.BOSCH_EXT_HUD.value

    if 0x184 in fingerprint[CAN.pt]:
      ret.flags |= HondaFlags.HYBRID.value
    # some Nidec hybrids (Clarity) report brake hold via BRAKE_HOLD_HYBRID_ALT (0x223) instead of VSA_STATUS
    if (ret.flags & HondaFlags.NIDEC) and (ret.flags & HondaFlags.HYBRID) and 0x223 in fingerprint[CAN.pt]:
      ret.flags |= HondaFlags.HYBRID_ALT_BRAKEHOLD.value

    # accord-e4 branch: the 9G here is the car on the 0xE4 EPS (accord_e4.py). Not fingerprinted (7.0 picks the 9G in
    # the vehicle picker, and the EPS may not answer a version read); one constant controls it. Excludes TI and SSV3.
    from opendbc.car.honda import values as honda_values
    if candidate == CAR.HONDA_ACCORD_9G and honda_values.ACCORD_9G_E4_EPS:
      ret.flags |= HondaFlags.EPS_E4.value

    if candidate in MANUAL_TRANS_CARS and all(msg not in fingerprint[CAN.pt] for msg in (0x191, 0x1A3)):
      ret.transmissionType = TransmissionType.manual
    elif 0x191 in fingerprint[CAN.pt] and "GEARBOX_CVT" in CANDBC(DBC[candidate][Bus.pt]).name_to_msg:
      # Traditional CVTs, gearshift position in GEARBOX_CVT
      ret.transmissionType = TransmissionType.cvt
    else:
      # Traditional autos, direct-drive EVs and eCVTs, gearshift position in GEARBOX_AUTO
      ret.transmissionType = TransmissionType.automatic

    ret.lateralTuning.pid.kiBP, ret.lateralTuning.pid.kpBP = [[0.], [0.]]
    ret.lateralTuning.pid.kf = 0.00006  # conservative feed-forward
    ret.steerActuatorDelay = 0.1

    if ret.flags & HondaFlags.BOSCH:
      ret.longitudinalActuatorDelay = 0.5 # s
      if ret.flags & HondaFlags.BOSCH_RADARLESS:
        ret.stopAccel = CarControllerParams.BOSCH_ACCEL_MIN  # stock uses -4.0 m/s^2 once stopped but limited by safety model
    else:
      # default longitudinal tuning for all hondas
      ret.longitudinalTuning.kiBP = [0., 5., 35.]
      ret.longitudinalTuning.kiV = [1.2, 0.8, 0.5]

    # logging-only queries (e.g. the EPS serial number) are not firmware images; counting them made every
    # allow-listed modified EPS look unknown and forced dashcam (seen on 39990-TBA,C020, 2026-10-21)
    eps_observations = [fw for fw in car_fw if fw.ecu == "eps" and not fw.logging]
    # "," marks a modified (PTM) image, "+" a PTM 2.0 / angle PTM image (Clarity build 0x05 on); unknown ones go dashcam
    modified_eps = any(b"," in fw.fwVersion or b"+" in fw.fwVersion for fw in eps_observations)
    eps_addressed = all(fw.address == 0x18DA30F1 and fw.subAddress == 0 for fw in eps_observations)
    eps_modified = bool(modified_eps) and eps_addressed and all(
      fw.fwVersion in MODIFIED_EPS_FW.get(candidate, ()) for fw in eps_observations)
    # The Accord angle-loop firmware is a comma image too, but not a torque-mod one: it never takes EPS_MODIFIED.
    eps_angle_loop = candidate == CAR.HONDA_ACCORD and modified_eps and eps_addressed and all(
      is_accord_eps_angle_loop_fw(fw.fwVersion) for fw in eps_observations)
    # the 9G's 0xE4 EPS may report "+T2F+L310": that is the E4 car (accord_e4.py), not an unknown modified image
    eps_e4 = bool(ret.flags & HondaFlags.EPS_E4) and all(is_e4_eps_fw(fw.fwVersion) for fw in eps_observations)
    if eps_modified:
      ret.flags |= HondaFlags.EPS_MODIFIED.value
    elif modified_eps and not eps_angle_loop and not eps_e4:
      ret.dashcamOnly = True
    # No torque-PTM tune on this branch: an angle image runs the STOCK firmware in its torque mode, and with the angle setting
    # off the startup hook clears EPS_MODIFIED (honda_meps_angle_mode.apply_angle_mode), so torque mode is stock end to end

    # VGR is selected by the exact EPS image, not by vehicle family. Unknown firmware gets no VGR override and
    # keeps the normal fixed steer ratio.
    vgr_profile = get_honda_vgr_profile(car_fw)
    if vgr_profile is not None:
      ret.flags |= int(HONDA_VGR_PROFILE_FLAGS[vgr_profile])

    if candidate == CAR.HONDA_CIVIC:
      ret.lateralTuning.pid.kpV, ret.lateralTuning.pid.kiV = [[1.1], [0.33]]

    elif candidate in (CAR.HONDA_CIVIC_BOSCH, CAR.HONDA_CIVIC_BOSCH_DIESEL):
      ret.lateralTuning.pid.kpV, ret.lateralTuning.pid.kiV = [[0.8], [0.24]]

    elif candidate in (CAR.HONDA_CIVIC_2022, CAR.HONDA_PRELUDE_6G):
      ret.lateralTuning.pid.kpBP, ret.lateralTuning.pid.kpV = [[0, 10], [0.05, 0.5]]
      ret.lateralTuning.pid.kiBP, ret.lateralTuning.pid.kiV = [[0, 10], [0.0125, 0.125]]

    elif candidate == CAR.HONDA_ACCORD:
      ret.lateralTuning.pid.kpV, ret.lateralTuning.pid.kiV = [[0.6], [0.18]]
      if eps_angle_loop:
        # the EPS closes the angle loop, openpilot sends the setpoint
        ret.flags |= HondaFlags.EPS_ANGLE_LOOP_FW.value
        ret.steerControlType = structs.CarParams.SteerControlType.angle
        ret.steerActuatorDelay = CarControllerParams.ANGLE_STEER_ACTUATOR_DELAY
        ret.steerRatio = ACCORD_ANGLE_LOOP_STEER_RATIO
        # the onroad torque bar divides by this; the torque fit's 0.32 m/s^2 means nothing to an angle setpoint
        ret.maxLateralAccel = MAX_LATERAL_ACCEL

    elif candidate == CAR.HONDA_ACCORD_11G:
      ret.longitudinalActuatorDelay = 0.05
      ret.steerActuatorDelay = 0.3
      ret.lateralTuning.init("pid")
      ret.lateralTuning.pid.kf = 0.000035
      ret.lateralTuning.pid.kpBP = [0.0]
      ret.lateralTuning.pid.kiBP = [0.0]
      ret.lateralTuning.pid.kpV = [0.115]
      ret.lateralTuning.pid.kiV = [0.052]

    elif candidate == CAR.ACURA_ILX:
      ret.lateralTuning.pid.kpV, ret.lateralTuning.pid.kiV = [[0.8], [0.24]]

    elif candidate in (CAR.HONDA_CRV, CAR.HONDA_CRV_EU, CAR.HONDA_CRV_SA):
      ret.lateralTuning.pid.kpV, ret.lateralTuning.pid.kiV = [[0.8], [0.24]]
      ret.wheelSpeedFactor = 1.025

    elif candidate == CAR.HONDA_CRV_5G:
      ret.lateralTuning.pid.kpBP, ret.lateralTuning.pid.kpV = [[0, 10], [0.16, 0.64]]
      ret.lateralTuning.pid.kiBP, ret.lateralTuning.pid.kiV = [[0, 10], [0.048, 0.192]]
      ret.wheelSpeedFactor = 1.025

    elif candidate == CAR.HONDA_CRV_HYBRID:
      ret.lateralTuning.pid.kpV, ret.lateralTuning.pid.kiV = [[0.6], [0.18]]
      ret.wheelSpeedFactor = 1.025

    elif candidate == CAR.HONDA_FIT:
      ret.lateralTuning.pid.kpV, ret.lateralTuning.pid.kiV = [[0.2], [0.05]]

    elif candidate == CAR.HONDA_FREED:
      ret.lateralTuning.pid.kpV, ret.lateralTuning.pid.kiV = [[0.2], [0.05]]

    elif candidate in (CAR.HONDA_HRV, CAR.HONDA_HRV_3G):
      if candidate == CAR.HONDA_HRV:
        ret.lateralTuning.pid.kpV, ret.lateralTuning.pid.kiV = [[0.16], [0.025]]
        ret.wheelSpeedFactor = 1.025
      else:
        ret.lateralTuning.pid.kpV, ret.lateralTuning.pid.kiV = [[0.8], [0.24]]  # TODO: can probably use some tuning

    elif candidate == CAR.HONDA_FIT_4G:
      ret.steerActuatorDelay = 0.15
      CarInterfaceBase.configure_torque_tune(candidate, ret.lateralTuning)

    elif candidate == CAR.ACURA_INTEGRA:
      ret.lateralTuning.pid.kpV, ret.lateralTuning.pid.kiV = [[0.8], [0.24]]

    elif candidate == CAR.ACURA_ADX:
      ret.steerActuatorDelay = 0.15
      ret.lateralTuning.pid.kpBP, ret.lateralTuning.pid.kpV = [[0, 10], [0.05, 0.5]]
      ret.lateralTuning.pid.kiBP, ret.lateralTuning.pid.kiV = [[0, 10], [0.0125, 0.125]]

    elif candidate == CAR.HONDA_CLARITY:
      # angle mode, if chosen, is applied after this by card's startup hook (honda_meps_angle_mode.py)
      ret.lateralTuning.pid.kpV, ret.lateralTuning.pid.kiV = [[0.8], [0.24]]
      ret.stopAccel = 0.0

    elif candidate == CAR.ACURA_RDX:
      ret.lateralTuning.pid.kpV, ret.lateralTuning.pid.kiV = [[0.8], [0.24]]

    elif candidate == CAR.ACURA_RDX_3G:
      ret.lateralTuning.pid.kpV, ret.lateralTuning.pid.kiV = [[0.2], [0.06]]

    elif candidate == CAR.HONDA_ODYSSEY:
      ret.lateralTuning.pid.kpV, ret.lateralTuning.pid.kiV = [[0.28], [0.08]]

    elif candidate == CAR.HONDA_ODYSSEY_TWN:
      ret.lateralTuning.pid.kpV, ret.lateralTuning.pid.kiV = [[0.28], [0.08]]

    elif candidate == CAR.HONDA_PILOT:
      ret.lateralTuning.pid.kpV, ret.lateralTuning.pid.kiV = [[0.38], [0.11]]

    elif candidate == CAR.HONDA_RIDGELINE:
      ret.lateralTuning.pid.kpV, ret.lateralTuning.pid.kiV = [[0.38], [0.11]]

    elif candidate in (CAR.HONDA_INSIGHT, CAR.HONDA_NBOX_2G):
      ret.lateralTuning.pid.kpV, ret.lateralTuning.pid.kiV = [[0.6], [0.18]]

    elif candidate in (CAR.HONDA_E, CAR.HONDA_E_ADVANCE):
      ret.lateralTuning.pid.kpV, ret.lateralTuning.pid.kiV = [[0.6], [0.18]] # TODO: can probably use some tuning

    elif candidate == CAR.HONDA_ODYSSEY_5G_MMR:
      CarInterfaceBase.configure_torque_tune(candidate, ret.lateralTuning)
      ret.steerActuatorDelay = 0.15
      if not ret.openpilotLongitudinalControl:
        # When using stock ACC, the radar intercepts and filters steering commands the EPS would otherwise accept
        ret.minSteerSpeed = 70. * CV.KPH_TO_MS

    else:
      ret.steerActuatorDelay = 0.15
      CarInterfaceBase.configure_torque_tune(candidate, ret.lateralTuning)

    from opendbc.car.honda.parameter_profiles import apply_factory_profile
    apply_factory_profile(ret, candidate)

    if candidate == CAR.HONDA_ACCORD_9G and ret.flags & HondaFlags.EPS_E4:
      from opendbc.car.honda.accord_e4 import apply_e4_car_params
      apply_e4_car_params(ret)

    if candidate == CAR.HONDA_ACCORD_9G and ret.flags & HondaFlags.GAS_INTERCEPTOR:
      # 9G pedal long (6.x F12, c75153aab): the measured command -> accel lag is 0.40-0.50 s (2026-09-26..28 rlogs),
      # so 6.x ran LongitudinalActuatorDelay 0.30 in the planner and modeld from 2026-09-28 to the 7.0 port. 7.0 has no
      # such param and fell back to the 0.15 default; CarParams is the one place both read it from.
      ret.longitudinalActuatorDelay = ACCORD_9G_PEDAL_LONG_ACTUATOR_DELAY

    if candidate == CAR.ACURA_RDX_3G_MMR:
      # TODO: release from dashcam when there's enough driving data for torqued/paramsd to converge
      # only ever add dashcam here; a plain assignment cleared the unrecognized-modified-EPS dashcam set above
      ret.dashcamOnly = ret.dashcamOnly or is_release

    # These cars use alternate user brake msg (0x1BE)
    if 0x1BE in fingerprint[CAN.pt] and (candidate in (CAR.HONDA_ACCORD, CAR.HONDA_HRV_3G, CAR.ACURA_RDX_3G, CAR.ACURA_MDX_4G, CAR.ACURA_ADX) or
                                          ret.flags & HondaFlags.BOSCH_CANFD):
      ret.flags |= HondaFlags.BOSCH_ALT_BRAKE.value

    if ret.flags & HondaFlags.BOSCH_ALT_BRAKE:
      ret.safetyConfigs[-1].safetyParam |= HondaSafetyFlags.ALT_BRAKE.value
    if ret.flags & HondaFlags.NIDEC_ALT_SCM_MESSAGES:
      ret.safetyConfigs[-1].safetyParam |= HondaSafetyFlags.NIDEC_ALT.value
    if ret.openpilotLongitudinalControl and ret.flags & HondaFlags.BOSCH:
      ret.safetyConfigs[-1].safetyParam |= HondaSafetyFlags.BOSCH_LONG.value
      if candidate == CAR.ACURA_RDX_3G:
        ret.safetyConfigs[-1].safetyParam |= HondaSafetyFlags.RDX_HIGH_GAS.value
    if ret.flags & HondaFlags.BOSCH_RADARLESS:
      ret.safetyConfigs[-1].safetyParam |= HondaSafetyFlags.RADARLESS.value
    if ret.flags & HondaFlags.BOSCH_CANFD:
      ret.safetyConfigs[-1].safetyParam |= HondaSafetyFlags.BOSCH_CANFD.value
      if candidate == CAR.HONDA_ACCORD_11G:
        ret.safetyConfigs[-1].safetyParam |= HondaSafetyFlags.BOSCH_CANFD_MVL.value

    # min speed to enable ACC. if car can do stop and go, then set enabling speed
    # to a negative value, so it won't matter. Otherwise, add 0.5 mph margin to not
    # conflict with PCM acc
    ret.autoResumeSng = (bool(ret.flags & HondaFlags.BOSCH) and not (candidate == CAR.HONDA_FIT_4G and not ret.openpilotLongitudinalControl)) or \
      candidate in (CAR.HONDA_CIVIC, CAR.HONDA_CLARITY) or bool(ret.flags & HondaFlags.GAS_INTERCEPTOR)
    if ret.transmissionType == TransmissionType.manual and not ret.openpilotLongitudinalControl:
      ret.autoResumeSng = False
    if ret.autoResumeSng:
      ret.minEnableSpeed = -1.
    elif candidate == CAR.HONDA_ODYSSEY_TWN:
      ret.minEnableSpeed = 19. * CV.MPH_TO_MS
    elif candidate == CAR.HONDA_FIT_4G:
      ret.minEnableSpeed = 30. * CV.KPH_TO_MS
    else:
      ret.minEnableSpeed = 25.51 * CV.MPH_TO_MS

    ret.steerLimitTimer = 0.8
    ret.radarDelay = 0.1

    return ret

  @staticmethod
  def init(CP, can_recv, can_send, communication_control=None):
    if CP.flags & HondaFlags.BOSCH and not (CP.flags & HondaFlags.BOSCH_RADARLESS) and CP.openpilotLongitudinalControl:
      # 0x80 silences response
      if communication_control is None:
        communication_control = bytes([uds.SERVICE_TYPE.COMMUNICATION_CONTROL, 0x80 | uds.CONTROL_TYPE.DISABLE_RX_DISABLE_TX,
                                       uds.MESSAGE_TYPE.NORMAL_AND_NETWORK_MANAGEMENT])
      disable_ecu(can_recv, can_send, bus=CanBus(CP).pt, addr=0x18DAB0F1, com_cont_req=communication_control)

  @staticmethod
  def deinit(CP, can_recv, can_send):
    communication_control = bytes([uds.SERVICE_TYPE.COMMUNICATION_CONTROL, 0x80 | uds.CONTROL_TYPE.ENABLE_RX_ENABLE_TX,
                                   uds.MESSAGE_TYPE.NORMAL_AND_NETWORK_MANAGEMENT])
    CarInterface.init(CP, can_recv, can_send, communication_control)
