"""On-screen notice when the LKAS button arms or disarms Always On Lateral.

Presentation only: it reads the latch the intent owner already published and never changes it. It is shown
only for the LKAS-armed latch (master setting off), where nothing else tells the driver which state a press left.
"""

from openpilot.selfdrive.selfdrived.events import Alert, AlertSize, AlertStatus, AudibleAlert, Priority, VisualAlert
from openpilot.starpilot.aol.wire import INTENT_SERVICE, decode_intent

ENABLED_TEXT = "Always On Lateral Enabled"
DISABLED_TEXT = "Always On Lateral Disabled"
ALERT_TYPE = "alwaysOnLateralLatch/warning"
EVENT_TYPE = "alwaysOnLateralLatch"
NOTICE_NS = 3_000_000_000


def latch_state(sm, settings) -> bool | None:
  """The published latch for the LKAS-armed mode, or None when it is unknown or another mode is active."""
  if settings is None or not getattr(settings, 'lkas_arm_only', False):
    return None
  try:
    if not (sm.seen[INTENT_SERVICE] and sm.alive[INTENT_SERVICE] and sm.valid[INTENT_SERVICE]):
      return None
    intent = decode_intent(sm[INTENT_SERVICE])
  except (AttributeError, KeyError, TypeError, ValueError):
    return None
  return None if intent is None else bool(intent.allowedLatch)


class LatchNotice:
  def __init__(self):
    self.latched: bool | None = None
    self.until_ns = 0

  def observe(self, latched: bool | None, now_ns: int) -> Alert | None:
    """Show the new state for NOTICE_NS after a known state changes; the first known state is silent."""
    if latched is None:
      # Unknown is not a change: a start-up, a mode change or a stale wire must not announce anything.
      self.latched, self.until_ns = None, 0
      return None
    if self.latched is not None and latched != self.latched:
      self.until_ns = now_ns + NOTICE_NS
    self.latched = latched
    if now_ns >= self.until_ns:
      return None
    alert = Alert(ENABLED_TEXT if latched else DISABLED_TEXT, "", AlertStatus.normal, AlertSize.small,
                  Priority.LOW, VisualAlert.none, AudibleAlert.none, .1)
    alert.alert_type, alert.event_type = ALERT_TYPE, EVENT_TYPE
    return alert
