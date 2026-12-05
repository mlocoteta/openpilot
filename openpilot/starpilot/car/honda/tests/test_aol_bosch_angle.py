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
    assert not native_profile_supported(BOSCH, base | 0x1000 | (1 << 13))


def test_nidec_unchanged():
  assert native_profile_supported(NIDEC, 544 | 4096) and not native_profile_supported(NIDEC, 2 | 4096)


def test_nidec_angle_profile_words_are_native_profiles():
  # 12-01 Fit tester (Biscuit-Labs#149): Nidec alt 4 | angle 4096 | profile 7 << 13 = 61444. Masking only the angle bit refused
  # pandad's receipt, AOL went critical and selfdrived raised controlsMismatch from boot.
  assert native_profile_supported(NIDEC, 61444)
  for base in (0, 4, 260, 544, 548, 804):
    for profile in range(8):
      assert native_profile_supported(NIDEC, base | 0x1000 | (profile << 13))
  for base in (2, 3, 0x40, 0x100):
    assert not native_profile_supported(NIDEC, base | 0x1000 | (7 << 13))


def test_accord_row_8_word_is_native_profile():
  # 12-05: the Accord's own panda row 8 rides on Bosch param bit 8 (profile bit 3); 4353 = stock ACC 1 | angle | row 8
  assert native_profile_supported(BOSCH, 4353)
  # row 9..15 are empty: refused like any unlisted word
  assert not native_profile_supported(BOSCH, 1 | 0x1000 | 0x100 | (1 << 13))
