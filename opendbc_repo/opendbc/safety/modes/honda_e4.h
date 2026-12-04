#pragma once

#include "opendbc/safety/declarations.h"

// 9G Accord (Nidec) on the modified EPS that takes STEERING_CONTROL 0xE4 over CAN (opendbc/car/honda/accord_e4.py).
// Set by HONDA_PARAM_ACCORD_E4 on the Nidec safety word; stripped before every other Nidec profile check
// (honda_e4_reset), like the TI bit. Never together with the TI bit (TI wins, this rule is off).
//
// The plain Nidec 0xE4 rule (zero torque unless lateral controls are allowed) still applies. On top of it, every
// 0xE4 frame on this car must have |STEER_TORQUE| <= HONDA_E4_MAX_STEER and change by at most HONDA_E4_MAX_RATE
// from the last allowed frame. A cut straight to 0 is always allowed. A violation blocks the frame and the next
// one is measured from 0.
//
// Build 1: stock ceiling, native units. FLAG, not implemented: Build 2 (6x torque) needs HONDA_E4_MAX_STEER and
// HONDA_E4_MAX_RATE raised here together with accord_e4.py E4_STEER_MAX / E4_TORQUE_SCALE.
#define HONDA_PARAM_ACCORD_E4 16384U  // HondaSafetyFlags.ACCORD_E4; no other Honda param bit may use this
#define HONDA_E4_MAX_STEER 3840       // accord_e4.py E4_STEER_MAX = DBC STEER_TORQUE range = EPS internal clamp
// Controller: Honda STEER_DELTA_UP/DOWN = 3 full scales per second -> 3840 * 3 / 100 = 115.2 counts per 10 ms
// frame, +1 for int() truncation of the two frames.
#define HONDA_E4_MAX_RATE 116

static bool honda_e4 = false;
static int honda_e4_torque_last = 0;

// Returns the Nidec param without the E4 bit. ti: the TI bit was set on the same word.
static uint16_t honda_e4_reset(uint16_t param, bool ti) {
  honda_e4 = GET_FLAG(param, HONDA_PARAM_ACCORD_E4) && !ti;
  honda_e4_torque_last = 0;
  return (uint16_t)(param & (uint16_t)(~HONDA_PARAM_ACCORD_E4));
}

// 0xE4 on this car: STEER_TORQUE is bytes 0-1, signed big-endian (DBC 7|16@0-)
static bool honda_e4_tx(const CANPacket_t *msg) {
  bool allowed = true;
  if (honda_e4 && (msg->addr == 0xE4U)) {
    const int torque = to_signed((msg->data[0] << 8) | msg->data[1], 16);
    bool violation = (torque > HONDA_E4_MAX_STEER) || (torque < -HONDA_E4_MAX_STEER);
    if (!lateral_controls_allowed()) {
      violation |= (torque != 0);
    } else if (torque != 0) {
      const int delta = torque - honda_e4_torque_last;
      violation |= (delta > HONDA_E4_MAX_RATE) || (delta < -HONDA_E4_MAX_RATE);
    } else {
      // a cut to zero is always allowed
    }
    honda_e4_torque_last = violation ? 0 : torque;
    allowed = !violation;
  }
  return allowed;
}
