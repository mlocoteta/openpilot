"""SelfdriveD stale-carState grace hold for TransportPauseFeedback (kept apart for the 120 KB file limit)."""
import sys

from openpilot.starpilot.aol.runtime import AXIS_MAX_AGE_NS, STALE_ALERT_NS


def stale_alert_ns() -> int:
  # Honor tests patching selfdrived.AOL_STALE_ALERT_NS directly without importing selfdrived inside card.
  selfdrived_mod = sys.modules.get('openpilot.selfdrive.selfdrived.selfdrived')
  if selfdrived_mod is not None and hasattr(selfdrived_mod, 'AOL_STALE_ALERT_NS'):
    return int(selfdrived_mod.AOL_STALE_ALERT_NS)
  return STALE_ALERT_NS


def grace_prior_signature(self, previous, axis, event_ns):
  """While the grace hold is active, availability retention dates from the signature before the grace."""
  if (self.stale_grace_source_ns and previous is not None and
      previous[5] == 'availabilityPause' and previous[8] == 0 and not previous[9] and
      self.stale_grace_prior_signature is not None and
      (max(int(axis.faultEventMonoTime), event_ns) >= self.stale_grace_source_ns + stale_alert_ns() or
       event_ns > previous[6])):
    return self.stale_grace_prior_signature
  return previous


def lateral_only_prior(self, prior, axis, event_ns, stamp):
  """The signature retention dates from was nominal LAT-only, or an already retained source-zero pause of this event."""
  return bool(prior[11] and not prior[12] and prior[13] and not prior[10] and
    (prior[9] and prior[5] == 'none' or (self.retention_verified or self.retention_started_ns) and
     prior[5] == 'availabilityPause' and prior[8] == 0 and not prior[9] and
     (prior[6] == axis.faultEventMonoTime or
      self.retention_verified and 0 < prior[6] <= axis.faultEventMonoTime == event_ns <= stamp)))


def silent_pause(self, cp, cs, native, previous, stamp, stock_user):
  """Return (silent_fresh, honda_pedal) for the availability retention."""
  # Date a silent pause from the newest nominal LAT axis; lateral_source_ns can be minutes old.
  if (previous is not None and previous[0] == self.session and previous[5] == 'none' and
      previous[9] and previous[11] and previous[13] and 0 < previous[8] <= previous[2] <= stamp):
    self.silent_source_ns = int(previous[8])
  silent_source_ns = max(self.lateral_source_ns, self.silent_source_ns)
  # SelfdriveD's <100 ms stale-carState grace publishes availabilityPause with source 0 and no fault event:
  # a silent pause, an issue only with no fault/userDisable and inside that grace (route 000000f1 seg 8).
  silent_fresh = bool(0 < silent_source_ns <= stamp and stamp - silent_source_ns < STALE_ALERT_NS)
  # Honda stock ACC off: held gas or brake is normal LAT-only, admitted for a young pause only.
  honda_pedal = bool(cp.brand == 'honda' and stock_user is not None and silent_fresh and
    (cs.brakePressed or cs.gasPressed) and not cs.regenBraking and self.lateral_only_baseline and
    not native.requestedLongitudinal and not native.longitudinalAllowed)
  return silent_fresh, honda_pedal


def in_stale_grace(self, host_source_off, stamp):
  # A user disable inside the stale-carState grace ends it, whether or not the hold has started
  # (a non-stock cancel makes the hold refuse, so it can arrive here first). Elsewhere keep the base
  # rule: a blanket users reject broke held-gas source-expiry recovery on HKG CAN-FD.
  return bool(self.stale_grace_source_ns or host_source_off and
    0 < self.lateral_source_ns <= stamp and stamp - self.lateral_source_ns < stale_alert_ns())


def grace_refuses_occurrence(self, occurrence, issue, previous, event_ns):
  """While the hold is active, only an occurrence past the grace or a newer issue event may start retention."""
  return bool(self.stale_grace_source_ns and not (
    occurrence >= self.stale_grace_source_ns + stale_alert_ns() or
    issue and previous is not None and event_ns > previous[6]))


def stale_grace_hold_current(self, sm, cp, cs, axis, stamp, now_ns, *, latched, current, continuity, producer, signature):
  """`self` is the TransportPauseFeedback. Hold an active latch across SelfdriveD's <100 ms stale-carState alert grace without renewing baselines."""
  from openpilot.starpilot.aol import transport_pause as tp  # cycle: transport_pause imports this module
  stale_alert_ns_ = stale_alert_ns()
  if (stale_alert_ns_ <= 0 or not latched or self.failed or self.paused or self.pending_event or
      self.retention_started_ns or self.source_retention_started_ns or
      not current or not continuity or not self.session or tp.cp_identity(cp) != self.cp):
    return False
  if (str(axis.faultReason) != 'availabilityPause' or str(axis.mode) != 'off' or
      axis.lateralActive or axis.longitudinalActive or axis.desiredLongitudinal or
      str(axis.sessionId) != self.session or str(axis.faultSessionId) != self.session or
      not producer or str(getattr(axis, 'intentProducerSessionId', '')) != producer or
      not 0 < axis.faultEventMonoTime <= stamp):
    return False
  previous = self.signature
  if previous is None or previous[0] != self.session or previous[7] != self.session or previous[14:16] != signature[14:16]:
    return False
  if self.stale_grace_source_ns:
    if previous[5] != 'availabilityPause' or previous[9] or previous[10] or self.stale_grace_prior_signature is None:
      return False
    grace_source_ns = self.stale_grace_source_ns
    prior = self.stale_grace_prior_signature
    if prior[14:16] != signature[14:16]:
      return False
  else:
    if (previous[5] != 'none' or not (previous[9] or previous[10] or (previous[11] and previous[13])) or
        not 0 < previous[8] <= previous[2] <= now_ns):
      return False
    if previous[9] and (self.lateral_source_ns != previous[8] or
        not 0 < self.lateral_baseline_ns <= now_ns or
        producer != self.availability_producer or
        signature[15] != self.availability_epoch or not self.lateral_inventory):
      return False
    grace_source_ns = int(previous[8])
    prior = previous
  if not (0 < grace_source_ns <= now_ns and now_ns - grace_source_ns < stale_alert_ns_):
    return False
  if not (axis.sourceCarStateMonoTime == 0 or
          axis.sourceCarStateMonoTime == grace_source_ns and now_ns - grace_source_ns > AXIS_MAX_AGE_NS):
    return False
  if prior[11] and axis.desiredLateral and not axis.nativeAcknowledged:
    return False
  event_ns = int(sm.logMonoTime['onroadEvents'])
  if (not sm.seen['onroadEvents'] or not sm.valid['onroadEvents'] or not sm.alive['onroadEvents'] or
      not 0 < event_ns <= now_ns or now_ns - event_ns > 1_500_000_000):
    return False
  native = tp._healthy_transport_native(sm, cp, cs, self.session, now_ns)
  if native is None or not native.pandaInventory:
    return False
  inventory = (native.pandaSerial, tuple(p.hardwareSerial for p in native.pandaInventory))
  expected_inventory = self.lateral_inventory if prior[9] and self.lateral_inventory is not None else self.healthy_inventory
  if (expected_inventory is None or inventory != expected_inventory or
      native.observedMonoTime < max(self.healthy_native_ns, self.lateral_native_ns)):
    return False
  if axis.desiredLateral and not (native.requestedLateral and native.lateralAllowed):
    return False
  events = sm['onroadEvents']
  stock_user = tp.stock_lateral_user_event(cp)
  allow_stock_user = bool(not prior[10] and not axis.desiredLongitudinal and stock_user is not None and
    tp.stock_lateral_off(cp, cs, native))
  if any(event.immediateDisable or event.softDisable or
         (event.userDisable and not (allow_stock_user and event.name == stock_user))
         for event in events):
    return False
  self.stale_grace_source_ns = grace_source_ns
  self.stale_grace_prior_signature = prior
  self.sequence = int(axis.sequence)
  self.signature = signature
  return True
