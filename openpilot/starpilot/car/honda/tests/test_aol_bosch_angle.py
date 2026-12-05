from opendbc.car.structs import car
from openpilot.starpilot.car.honda.aol import native_profile_supported

BOSCH = int(car.CarParams.SafetyModel.hondaBosch)
NIDEC = int(car.CarParams.SafetyModel.hondaNidec)


def test_bosch_angle_words_are_native_profiles():
  # 11-24 CR-V A220/A040 testers: stock ACC 0x3001, alpha long 0x3823 (angle bit 4096 + profile 1 in bits 15:13). Unmasked,
  # the native receipt refused them, pandad never published aolSafetyWire and Set raised commIssue.
  for word in (0x3001, 0x3823):
    assert native_profile_supported(BOSCH, word)
  for base in (1, 0x823, 2211):
    for profile in range(8):
      assert native_profile_supported(BOSCH, base | 0x1000 | (profile << 13))


def test_unlisted_bosch_words_stay_refused_with_angle_bits():
  for base in (2, 3, 0x40, 0x100):
    assert not native_profile_supported(BOSCH, base)
  for base in (2, 3, 0x40):     # 0x100 is profile bit 3 once the angle bit is set (below)
    assert not native_profile_supported(BOSCH, base | 0x1000 | (1 << 13))


def test_bit_8_is_a_profile_bit_only_with_the_angle_bit():
  # profiles 8-15 carry bit 3 in param bit 8 (opendbc angle_profiles.safety_param_bits; honda.h honda_param_without_angle)
  for profile in range(16):
    bits = 0x1000 | ((profile & 7) << 13) | (0x100 if profile & 8 else 0)
    assert native_profile_supported(NIDEC, 4 | bits) and native_profile_supported(BOSCH, 1 | bits)
  assert not native_profile_supported(BOSCH, 1 | 0x100)          # without the angle bit, 0x100 is an unlisted Bosch word
  assert native_profile_supported(NIDEC, 260) and native_profile_supported(NIDEC, 804)   # the Odyssey TWN words


def test_nidec_unchanged():
  assert native_profile_supported(NIDEC, 544 | 4096) and not native_profile_supported(NIDEC, 2 | 4096)


def test_nidec_angle_profile_words_are_native_profiles():
  # 12-01 Fit tester (Biscuit-Labs#149): Nidec alt 4 | angle 4096 | profile 7 << 13 = 61444. Masking only the angle bit refused
  # pandad's receipt, AOL went critical and selfdrived raised controlsMismatch from boot.
  assert native_profile_supported(NIDEC, 61444)
  for base in (0, 4, 260, 544, 548, 804):
    for profile in range(8):
      assert native_profile_supported(NIDEC, base | 0x1000 | (profile << 13))
  for base in (2, 3, 0x40):
    assert not native_profile_supported(NIDEC, base | 0x1000 | (7 << 13))


def test_accord_row_8_word_is_native_profile():
  # 12-05: the 10th-gen Accord's panda row 8 = bit 8 alone (4353 = stock ACC 1 | angle | row 8); the 9th-gen Accord's
  # row 9 = bit 8 + 1 << 13 on its Nidec word
  assert native_profile_supported(BOSCH, 4353)
  assert native_profile_supported(NIDEC, 0x1000 | 0x100 | (1 << 13))
