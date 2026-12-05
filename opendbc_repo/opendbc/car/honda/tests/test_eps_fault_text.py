import os
import tempfile
from types import SimpleNamespace

from opendbc.car.honda.meps.protocol import V3_BUILDS
from opendbc.car.honda.eps_fault_text import FaultTextPublisher, MAX_AGE_S, describe, read_fault_text


def status(fault="", build=0x15, enabled=True):
  return SimpleNamespace(fault=fault, build_id=build, enabled=enabled)


def test_describe_names_every_interlock_fault():
  assert describe("", 0x15) == ""
  assert V3_BUILDS == {0x15}
  lowest = min(V3_BUILDS)
  for fault, build in (("unknown_build", 0x0B), ("unknown_build", 0x0D), ("unknown_build", 0x0E), ("unknown_build", 0x14),
                       ("unsupported_build", 0x04), ("unsupported_build", 0x02)):   # v2 / prototype / v1 telemetry builds
    text = describe(fault, build)
    assert f"{build:#04x}" in text and "not supported" in text and "flash build 0x15 or newer" in text
  newer = max(V3_BUILDS) + 1
  text = describe("unknown_build", newer)                    # a build this openpilot does not know yet
  assert f"{newer:#04x}" in text and "newer than this openpilot" in text and "update openpilot" in text
  assert "not reporting" in describe("no_status", 0)
  assert "lost" in describe("lost", 0x15)
  assert "angle mode" in describe("inactive_mode", 0x15).lower()
  assert "authority_zero" in describe("loop_not_running (AUTHORITY_ZERO)", 0x15)
  assert "target_held" in describe("angle_fault (TARGET_HELD)", 0x15)
  assert describe("something_new", 1).startswith("EPS interlock")


def test_publish_read_clear_and_staleness():
  with tempfile.TemporaryDirectory() as d:
    path = os.path.join(d, "fault")
    t = [100.0]
    pub = FaultTextPublisher(path, clock=lambda: t[0])
    assert read_fault_text(path) == ""                       # nothing yet: generic alert
    pub.update(status("unknown_build", build=0x0B))
    now = os.stat(path).st_mtime
    assert "flash build 0x15 or newer" in read_fault_text(path, now)
    assert read_fault_text(path, now + MAX_AGE_S + 1) == ""  # dead card: stale, generic alert
    pub.update(status(""))                                   # fault cleared
    assert read_fault_text(path, os.stat(path).st_mtime) == ""
    pub.update(status("unknown_build", enabled=False))       # interlock off: never publishes a fault
    assert read_fault_text(path, os.stat(path).st_mtime) == ""


def test_refresh_while_faulted_and_no_write_when_idle():
  with tempfile.TemporaryDirectory() as d:
    path = os.path.join(d, "fault")
    t = [0.0]
    pub = FaultTextPublisher(path, clock=lambda: t[0])
    pub.update(status(""))
    assert not os.path.exists(path)                          # a healthy car writes nothing
    pub.update(status("lost"))
    m0 = os.stat(path).st_mtime_ns
    t[0] = 0.1
    pub.update(status("lost"))
    assert os.stat(path).st_mtime_ns == m0                   # no churn inside the refresh window
    t[0] = 1.0
    pub.update(status("lost"))
    assert os.stat(path).st_mtime_ns >= m0                   # refreshed so selfdrived keeps seeing it


def test_unwritable_path_is_silent():
  pub = FaultTextPublisher("/nonexistent-dir/fault")
  pub.update(status("unknown_build"))                        # must not raise


def test_linear_angle_fault_named_when_interlock_is_clean():
  la = SimpleNamespace(enabled=True, fault_reason="linear_angle_mismatch")
  with tempfile.TemporaryDirectory() as d:
    path = os.path.join(d, "fault")
    pub = FaultTextPublisher(path, clock=lambda: 0.0)
    pub.update(status(""), la)
    assert "re-align" in read_fault_text(path, os.stat(path).st_mtime)
    pub.update(status("lost"), la)                           # the interlock fault wins: it is the root cause
    assert "status lost" in read_fault_text(path, os.stat(path).st_mtime)
    pub.update(status(""), SimpleNamespace(enabled=False, fault_reason="linear_angle_mismatch"))
    assert read_fault_text(path, os.stat(path).st_mtime) == ""
  for reason in ("linear_angle_mismatch", "linear_angle_not_aligned", "linear_angle_lost", "no_linear_angle"):
    assert not describe(reason, 0x15).startswith("EPS interlock"), reason
