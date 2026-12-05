import pytest

from opendbc.car import gen_empty_fingerprint, structs
from opendbc.car.fw_versions import match_fw_to_car
from opendbc.car.honda.hondacan import CanBus
from opendbc.car.honda.interface import CarInterface
from opendbc.car.honda.values import CAR, CarControllerParams, HondaFlags, MODIFIED_EPS_FW, is_angle_image

Ecu = structs.CarParams.Ecu
SOURCE_BASELINES = {
  CAR.HONDA_CLARITY: {
    (Ecu.shiftByWire, 0x18da0bf1, None): [
      b'54008-TRW-A910\x00\x00',
    ],
    (Ecu.vsa, 0x18da28f1, None): [
      b'57114-TRW-A010\x00\x00',
      b'57114-TRW-A020\x00\x00',
    ],
    (Ecu.eps, 0x18da30f1, None): [
      b'39990-TRW-A020\x00\x00',
      b'39990-TRW,A020\x00\x00',
    ],
    (Ecu.srs, 0x18da53f1, None): [
      b'77959-TRW-A210\x00\x00',
      b'77959-TRW-A220\x00\x00',
    ],
    (Ecu.gateway, 0x18daeff1, None): [
      b'38897-TRW-A010\x00\x00',
    ],
    (Ecu.fwdRadar, 0x18dab0f1, None): [
      b'36161-TRW-A110\x00\x00',
    ],
  },
  CAR.HONDA_CIVIC: {
    (Ecu.transmission, 416947953, None): b'28101-5CG-A040\x00\x00',
    (Ecu.vsa, 416950513, None): b'57114-TBA-A540\x00\x00',
    (Ecu.eps, 416952561, None): b'39990-TBA,A030\x00\x00',
    (Ecu.srs, 416961521, None): b'77959-TBA-A030\x00\x00',
    (Ecu.fwdRadar, 416985329, None): b'36161-TBA-A020\x00\x00',
    (Ecu.gateway, 417001457, None): b'38897-TBA-A010\x00\x00',
  },
  CAR.HONDA_ACCORD: {
    (Ecu.shiftByWire, 416943089, None): b'54008-TVC-A910\x00\x00',
    (Ecu.transmission, 416947953, None): b'28101-6A7-A220\x00\x00',
    (Ecu.electricBrakeBooster, 416951281, None): b'46114-TVA-A050\x00\x00',
    (Ecu.vsa, 416950513, None): b'57114-TVA-B040\x00\x00',
    (Ecu.eps, 416952561, None): b'39990-TBX-H120\x00\x00',
    (Ecu.srs, 416961521, None): b'77959-TBX-H230\x00\x00',
    (Ecu.hud, 416965105, None): b'78209-TVA-A010\x00\x00',
    (Ecu.fwdRadar, 416985329, None): b'36802-TBX-H140\x00\x00',
    (Ecu.fwdCamera, 416986609, None): b'36161-TBX-H130\x00\x00',
    (Ecu.gateway, 417001457, None): b'38897-TVA-A010\x00\x00',
  },
  CAR.HONDA_CIVIC_BOSCH: {
    (Ecu.transmission, 416947953, None): b'28101-5CG-A920\x00\x00',
    (Ecu.vsa, 416950513, None): b'57114-TBG-A330\x00\x00',
    (Ecu.eps, 416952561, None): b'39990-TBA-C120\x00\x00',
    (Ecu.srs, 416961521, None): b'77959-TBA-A060\x00\x00',
    (Ecu.fwdRadar, 416985329, None): b'36802-TBA-A150\x00\x00',
    (Ecu.fwdCamera, 416986609, None): b'36161-TBA-A130\x00\x00',
    (Ecu.gateway, 417001457, None): b'38897-TBA-A020\x00\x00',
    (Ecu.electricBrakeBooster, 416951281, None): b'39494-TGL-G030\x00\x00',
  },
  CAR.HONDA_CRV_5G: {
    (Ecu.transmission, 416947953, None): b'28101-5RG-A020\x00\x00',
    (Ecu.vsa, 416950513, None): b'57114-TLA-A040\x00\x00',
    (Ecu.eps, 416952561, None): b'39990-TLA,A040\x00\x00',
    (Ecu.electricBrakeBooster, 416951281, None): b'46114-TLA-A040\x00\x00',
    (Ecu.gateway, 417001457, None): b'38897-TLA-A010\x00\x00',
    (Ecu.fwdRadar, 416985329, None): b'36802-TLA-A040\x00\x00',
    (Ecu.fwdCamera, 416986609, None): b'36161-TLA-A060\x00\x00',
    (Ecu.srs, 416961521, None): b'77959-TLA-A240\x00\x00',
  },
}

KNOWN_CASES = (
  (CAR.HONDA_CLARITY, b'39990-TRW,A020\x00\x00'),   # the Clarity's ',' image: its 0x6A4 announcement tells whether it is an angle build
  (CAR.HONDA_CLARITY, b'39990+TRW+A020\x00\x00'),   # PTM 2.0 / angle PTM marker
)

# angle images, '+' in both separator slots (build 0x15; angle_profiles.py rows)
FLEET_CASES = (
  (CAR.ACURA_RDX_3G, b'39990+TJB+A220\x00\x00'),
  (CAR.ACURA_RDX_3G_MMR, b'39990+TJB+A220\x00\x00'),
  (CAR.HONDA_ODYSSEY, b'39990+THR+A020\x00\x00'),      # angle mode only once the Odyssey has a panda row
  (CAR.HONDA_FIT, b'39990+T5R+C030\x00\x00'),
  (CAR.HONDA_RIDGELINE, b'39990+T6Z+A110\x00\x00'),
  (CAR.HONDA_PILOT, b'39990+TG7+A070\x00\x00'),
  (CAR.HONDA_PILOT, b'39990+TG7+A060\x00\x00'),      # the same V850 build on the A060 app
  (CAR.HONDA_CIVIC, b'39990+TBA+A030\x00\x00'),
  (CAR.HONDA_CIVIC, b'39990+TEG+A010\x00\x00'),
  (CAR.HONDA_CIVIC_BOSCH, b'39990+TGG+A120\x00\x00'),
  (CAR.HONDA_CIVIC_BOSCH, b'39990+TBA+C020\x00\x00'),
  (CAR.HONDA_CIVIC_BOSCH, b'39990+TBA+C120\x00\x00'),
  (CAR.HONDA_CRV_5G, b'39990+TLA+A040\x00\x00'),
  (CAR.HONDA_CRV_5G, b'39990+TLA+A220\x00\x00'),
  (CAR.HONDA_INSIGHT, b'39990+TXM+A040\x00\x00'),
  (CAR.HONDA_ACCORD, b'39990+TVA+A160\x00\x00'),      # TVA build 0x15 on the stock A160 app (not the ',' angle-loop path)
)

# torque-PTM images (',' in the part number) are not supported on this branch (angle mode on build 0x15 only): dashcam
UNSUPPORTED_TORQUE_PTM_CASES = (
  (CAR.HONDA_CIVIC, b'39990-TBA,A030\x00\x00'),
  (CAR.HONDA_CIVIC, b'39990-TEG,A010\x00\x00'),
  (CAR.HONDA_ACCORD, b'39990-TVA,A150\x00\x00'),
  (CAR.HONDA_ACCORD, b'39990-TVA,A160\x00\x00'),
  (CAR.HONDA_ACCORD, b'39990-TVA,A340\x00\x00'),
  (CAR.HONDA_CIVIC_BOSCH, b'39990-TGG,A020\x00\x00'),
  (CAR.HONDA_CIVIC_BOSCH, b'39990-TGG,A120\x00\x00'),
  (CAR.HONDA_CIVIC_BOSCH, b'39990-TBA,C020\x00\x00'),
  (CAR.HONDA_CIVIC_BOSCH, b'39990-TBA,C120\x00\x00'),
  (CAR.HONDA_CRV_5G, b'39990-TLA,A040\x00\x00'),
  (CAR.HONDA_CRV_5G, b'39990-TLA,A220\x00\x00'),
  (CAR.HONDA_INSIGHT, b'39990-TXM,A040\x00\x00'),
  (CAR.ACURA_RDX_3G, b'39990-TJB,A220\x00\x00'),
  (CAR.ACURA_RDX_3G_MMR, b'39990-TJB,A220\x00\x00'),
  (CAR.HONDA_RIDGELINE, b'39990-T6Z,A110\x00\x00'),
  (CAR.HONDA_ODYSSEY, b'39990-THR,A020\x00\x00'),
)


def assert_stock_tune(candidate, version, cp):
  # no torque-PTM tune and no modified-EPS command maps on this branch: every supported image runs the stock tune and maps
  # in its torque mode (an angle image's firmware is stock in MODE 0)
  stock = params(candidate, [])
  assert str(cp.lateralTuning) == str(stock.lateralTuning)
  lookup, stock_lookup = CarControllerParams(cp), CarControllerParams(stock)
  assert lookup.STEER_LOOKUP == stock_lookup.STEER_LOOKUP and lookup.STEER_LOOKUP_V == stock_lookup.STEER_LOOKUP_V
  assert lookup.STEER_MAX == stock_lookup.STEER_MAX


def params(candidate, firmware):
  fingerprint = gen_empty_fingerprint()
  initial = CarInterface.get_params(candidate, fingerprint, [], False, False, False)
  fingerprint[CanBus(initial).pt][0x1A3] = 8
  return CarInterface.get_params(candidate, fingerprint, firmware, False, False, False)


def eps(version, address=0x18DA30F1, sub=0):
  return structs.CarParams.CarFw(ecu=Ecu.eps, address=address, subAddress=sub, fwVersion=version, brand="honda")


@pytest.mark.parametrize("candidate,version", KNOWN_CASES)
def test_exact_modified_eps_full_cohort_joint_matcher_and_final_cp(candidate, version):
  cohort = {key: values[0] if isinstance(values, list) else values for key, values in SOURCE_BASELINES[candidate].items()}
  cohort[(Ecu.eps, 0x18DA30F1, None)] = version
  firmware = [
    structs.CarParams.CarFw(ecu=ecu, address=address, subAddress=0 if sub is None else sub, fwVersion=value, brand="honda")
    for (ecu, address, sub), value in cohort.items()
  ]
  for allow_exact in (True, False):
    assert match_fw_to_car(firmware, "", allow_exact=allow_exact, log=False)[1] == {candidate}
  stock = params(candidate, [])
  cp = params(candidate, firmware)
  assert cp.flags & HondaFlags.EPS_MODIFIED
  assert not cp.dashcamOnly
  assert [(config.safetyModel.raw, config.safetyParam) for config in cp.safetyConfigs] == [
    (config.safetyModel.raw, config.safetyParam) for config in stock.safetyConfigs
  ]
  assert cp.openpilotLongitudinalControl == stock.openpilotLongitudinalControl
  assert cp.pcmCruise == stock.pcmCruise
  assert_stock_tune(candidate, version, cp)


@pytest.mark.parametrize("candidate,version", FLEET_CASES)
def test_fleet_angle_images_are_recognized_with_the_stock_tune(candidate, version):
  cp = params(candidate, [eps(version)])
  assert cp.flags & HondaFlags.EPS_MODIFIED
  assert not cp.dashcamOnly
  assert_stock_tune(candidate, version, cp)


@pytest.mark.parametrize("candidate,version", UNSUPPORTED_TORQUE_PTM_CASES)
def test_torque_ptm_images_are_dashcam_only(candidate, version):
  cp = params(candidate, [eps(version)])
  assert cp.dashcamOnly
  assert not cp.flags & HondaFlags.EPS_MODIFIED


@pytest.mark.parametrize("candidate,version", KNOWN_CASES + FLEET_CASES)
@pytest.mark.parametrize("case", ("unknown", "wrong-identity", "wrong-address", "wrong-subaddress", "mixed", "mixed-stock"))
def test_unrecognized_or_inconsistent_modified_eps_remains_dashcam(candidate, version, case):
  actual_candidate = CAR.HONDA_CRV_HYBRID if case == "wrong-identity" else candidate
  value = b"39990-UNKNOWN,0000\x00\x00" if case == "unknown" else version
  firmware = [eps(value, 0x18DA31F1 if case == "wrong-address" else 0x18DA30F1, 1 if case == "wrong-subaddress" else 0)]
  if case == "mixed":
    firmware.append(eps(b"39990-UNKNOWN,0000\x00\x00"))
  if case == "mixed-stock":
    firmware.append(eps(b"39990-UNKNOWN-0000\x00\x00"))
  cp = params(actual_candidate, firmware)
  assert cp.dashcamOnly
  assert not cp.flags & HondaFlags.EPS_MODIFIED


@pytest.mark.parametrize("candidate", tuple(SOURCE_BASELINES))
def test_stock_lookup_and_tunes_do_not_acquire_modified_marker(candidate):
  cp = params(candidate, [])
  assert not cp.flags & HondaFlags.EPS_MODIFIED
  lookup = CarControllerParams(cp)
  assert lookup.STEER_LOOKUP_V == lookup.STEER_LOOKUP


def test_recognized_modified_eps_inventory_is_exact_original_subset():
  assert set(KNOWN_CASES + FLEET_CASES) == {(car, version) for car, versions in MODIFIED_EPS_FW.items() for version in versions}


@pytest.mark.parametrize("candidate,expected", [(CAR.HONDA_CIVIC_BOSCH, 3840), (CAR.HONDA_INSIGHT, 3840),
                                                (CAR.HONDA_CIVIC_BOSCH_DIESEL, 4096)])
def test_stock_eps_command_range_stops_at_the_firmware_clamp(candidate, expected):
  # The Civic Bosch and Insight EPS clamp their command input at key 1663 = E4 3840 in stock firmware too, so a stock
  # car is sent 3840 as well (ns-bosch 31bec62c2c / 43e3698dc8); the diesel's EPS image has not been read.
  from opendbc.car.honda.interface import CarInterface
  from opendbc.car.honda.values import CarControllerParams
  CP = CarInterface.get_non_essential_params(candidate)
  assert not CP.flags & HondaFlags.EPS_MODIFIED
  ccp = CarControllerParams(CP)
  assert ccp.STEER_MAX == expected and ccp.STEER_LOOKUP == [-expected, 0, expected]


# a car without a panda angle-profile row (the Odyssey until a route measures its ratio) never gets angle mode: its angle image
# stays in stock torque mode either way (test_odyssey_angle_mode.py)
from opendbc.car.honda.angle_profiles import ANGLE_PROFILES  # noqa: E402
ANGLE_IMAGE_CASES = [(car, version) for car, versions in MODIFIED_EPS_FW.items() for version in versions if is_angle_image(version)
                     and (car == CAR.HONDA_CLARITY or car in ANGLE_PROFILES)]


def fingerprinted(candidate, version):
  # as get_car: CarParams with carFw set, the state card's startup hook sees
  cp = params(candidate, [eps(version)])
  cp.carFw = [eps(version)]
  return cp


@pytest.mark.parametrize("candidate,version", ANGLE_IMAGE_CASES)
def test_angle_image_torque_mode_is_stock(candidate, version):
  from opendbc.car.honda.honda_meps_angle_mode import angle_mode, apply_angle_mode
  # angle mode off: no modified-EPS behaviour anywhere (the firmware runs stock in MODE 0)
  cp = apply_angle_mode(fingerprinted(candidate, version), False)
  assert not cp.flags & HondaFlags.EPS_MODIFIED and not angle_mode(cp)
  assert CarControllerParams(cp).STEER_LOOKUP_V == CarControllerParams(params(candidate, [])).STEER_LOOKUP_V
  # angle mode on: the angle build
  cp = apply_angle_mode(fingerprinted(candidate, version), True)
  assert cp.flags & HondaFlags.EPS_MODIFIED and angle_mode(cp)
  assert cp.steerAtStandstill and cp.minSteerSpeed < 0   # angle mode steers to standstill whatever the stock tune says


def test_the_clarity_comma_image_is_untouched_by_the_angle_setting():
  # only a '+' angle image runs angle mode, so with the setting off it stays an interlock car on the stock tune
  from opendbc.car.honda.honda_meps_angle_mode import apply_angle_mode
  for candidate, version in KNOWN_CASES + FLEET_CASES:
    if is_angle_image(version):
      continue
    cp = apply_angle_mode(fingerprinted(candidate, version), False)
    assert cp.flags & HondaFlags.EPS_MODIFIED, (candidate, version)


def test_min_steer_speed_zero_is_no_gate():
  from opendbc.car.common.conversions import Conversions as CV
  from opendbc.car.honda.modified_eps import below_min_steer_speed
  assert not any(below_min_steer_speed(v, 0) for v in (0.0, -1e-5, -0.0, -0.3, 5.0))  # 0: never below, even on a negative vEgo
  assert below_min_steer_speed(-1e-5, 1) and below_min_steer_speed(0.0, 1)
  assert below_min_steer_speed(1 * CV.MPH_TO_MS - 1e-6, 1) and not below_min_steer_speed(1 * CV.MPH_TO_MS, 1)



def test_angle_images_fingerprint_exactly():
  # after a flash the EPS reports its '+' image (39990+TLA+A220); with only the '-'/',' forms listed the exact match failed
  # and the car fell to fuzzy matching (or dashcam). Every angle image of a platform that lists its EPS must match exactly.
  from opendbc.car.fw_versions import match_fw_to_car
  from opendbc.car.honda.fingerprints import FW_VERSIONS
  from opendbc.car.honda.values import MODIFIED_EPS_FW, is_angle_image
  checked = 0
  for car, images in MODIFIED_EPS_FW.items():
    fw = FW_VERSIONS.get(car, {})
    eps_keys = [k for k in fw if k[1] == 0x18da30f1]
    if not eps_keys:
      continue
    for image in filter(is_angle_image, images):
      if image.replace(b'+', b'-') not in fw[eps_keys[0]]:
        continue                                      # stock image not listed for this platform
      assert image in fw[eps_keys[0]], (car, image)
      live = [structs.CarParams.CarFw(ecu=ecu, fwVersion=(image if k == eps_keys[0] else vers[0]), address=addr,
                                      subAddress=sub or 0, brand="honda") for k, vers in fw.items() for ecu, addr, sub in [k]]
      exact, matches = match_fw_to_car(live, "", allow_fuzzy=False, log=False)
      assert exact and car in matches, (car, image, matches)
      checked += 1
  assert checked >= 14
