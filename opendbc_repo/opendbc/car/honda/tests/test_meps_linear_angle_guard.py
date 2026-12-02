"""openpilot's cross-check of the EPS linear angle (0x6A2 bytes 0-1) against the published angle of the same frame.

Biscuit-Labs#149: the Fit's 0x15 image published theta = -1.0 x 0x156. Its loop ran away until the firmware's own guard
cut it; this check would have refused to steer from the driver's first turn, 18 s before the engagement.
"""
import pytest

from opendbc.car.honda import steer_ratio as sr
from opendbc.car.honda.meps.linear_angle import (LinearAngle, MSG, MISMATCH_FRAMES, MIRROR_MIN_DEG, GROSS_DEG, GROSS_REL)


class CP:
  def __init__(self):
    self.ts_nanos = {MSG: {"COUNTER": 0}}
    self.vl = {MSG: {}}
    self.t = 0

  def frame(self, linear, published, ref_latched=1):
    self.t += 10_000_000
    self.ts_nanos[MSG]["COUNTER"] = self.t
    self.vl[MSG] = {"LINEAR_ANGLE": linear, "PUBLISHED_ANGLE": published, "REF_LATCHED": ref_latched}
    return self


def feed(la, cp, frames):
  reason = ""
  for linear, published in frames:
    reason = la.update(cp.frame(linear, published), 0x15)
  return reason


def test_mirrored_linear_angle_never_steers_again():
  la, cp = LinearAngle(True, required=True), CP()
  assert feed(la, cp, [(1.0, 1.0)] * 5) == "" and la.steer_ok
  # the 12-01 Fit: published turns left while the EPS's linear angle turns right
  assert feed(la, cp, [(-14.0, 16.7)] * MISMATCH_FRAMES) == "linear_angle_mirrored"
  assert not la.steer_ok
  # sticky: back at center with agreeing angles, still refused for the rest of the drive
  assert feed(la, cp, [(0.5, 0.5)] * 200) == "linear_angle_mirrored" and not la.steer_ok


def test_short_mirror_blip_does_not_trip():
  la, cp = LinearAngle(True, required=True), CP()
  feed(la, cp, [(-8.0, 8.0)] * (MISMATCH_FRAMES - 1) + [(8.0, 8.0)])
  assert not la.mirrored and la.steer_ok


def test_small_angles_of_opposite_sign_are_not_a_mirror():
  la, cp = LinearAngle(True, required=True), CP()
  assert feed(la, cp, [(-0.9 * MIRROR_MIN_DEG, 0.9 * MIRROR_MIN_DEG)] * 300) == "" and la.steer_ok


def test_gross_mismatch_is_temporary():
  la, cp = LinearAngle(True, required=True), CP()
  pub = 40.0
  bad = pub + GROSS_DEG + pub * GROSS_REL + 1.0
  assert feed(la, cp, [(bad, pub)] * MISMATCH_FRAMES) == "linear_angle_mismatch" and not la.steer_ok
  assert feed(la, cp, [(pub, pub)]) == "" and la.steer_ok


def test_pre_latch_frames_are_not_checked():
  la, cp = LinearAngle(True, required=True), CP()
  for _ in range(50):
    la.update(cp.frame(-20.0, 20.0, ref_latched=0), 0x15)
  assert not la.mirrored and la.gross_frames == 0


@pytest.mark.parametrize("profile", [p for p in sr.HONDA_VGR_INVERSE_BY_PROFILE if p != sr.HONDA_VGR_ACCORD_ANGLE_LOOP])
def test_every_linear_angle_rack_passes_across_its_range(profile):
  # The firmware VGR maps of the fleet's racks: published -> linear never flips sign and stays inside the gross limit
  inverse = sr.HONDA_VGR_INVERSE_BY_PROFILE[profile]
  la, cp = LinearAngle(True, required=True), CP()
  sweep = [p / 2 for p in range(-1000, 1001)] + [p / 2 for p in range(1000, -1001, -1)]
  for published in sweep:
    for _ in range(MISMATCH_FRAMES):
      assert la.update(cp.frame(sr.vgr_physical_to_linear(published, inverse), published), 0x15) == "", (profile, published)
  assert la.steer_ok
