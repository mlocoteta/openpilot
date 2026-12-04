#pragma once

#include "opendbc/safety/declarations.h"

// 9G Accord (Nidec) on the modified EPS that takes STEERING_CONTROL 0xE4 over CAN, ANGLE mode
// (opendbc/car/honda/accord_e4.py). Branch accord-e4-angle.
//
// HONDA_PARAM_ACCORD_E4 on the Nidec word turns on the Honda angle rule (honda.h honda_angle_tx_violation, the
// modified-EPS protocol v3 frame: DRIVE byte 2 = 0x4C, STANDBY 0x0D with target 0, the request bit never set, byte 3
// 0) with two differences from the MEPS angle profiles:
//  - the measured angle is the 9G's STEERING_SENSORS 0x156 (bytes 0-1, 0.1 deg, the same sign as the target), an RX
//    check (counter + checksum, 100 Hz); the EPS sends no 0x6A2 / 0x6A4 that we know of
//  - the 3.6 m/s^2 angle is the standard vehicle model with the 9G row below (HONDA_E4_ANGLE_PARAMS)
// The bit is a Bosch-only bit (CLASSIC_LONG_AOL) reused on Nidec, so it never meets the MEPS angle profile bits 15:13.
// It is stripped before every other Nidec check (pedal, stock AOL) and ignored when HONDA_PARAM_ANGLE is also set.
#define HONDA_PARAM_ACCORD_E4 2048U  // HondaSafetyFlags.ACCORD_E4

// HONDA_ACCORD_9G, must match openpilot's VehicleModel (CarSpecs: sR 17.5, wb 2.78, centerToFront 0.37, mass 3343 lb);
// test_honda_e4.py checks the slip factor against calc_slip_factor(VehicleModel(CP)).
static const AngleSteeringParams HONDA_E4_ANGLE_PARAMS = {
  .slip_factor = -0.0006033389,
  .steer_ratio = 17.5,
  .wheelbase = 2.78,
};

static bool honda_e4 = false;

// the 3.6 m/s^2 steering-wheel angle at speed (m/s, >= 1), 0.1 deg
static float honda_e4_angle_limit(float speed) {
  static const float MAX_LATERAL_ACCEL = ISO_LATERAL_ACCEL + (EARTH_G * AVERAGE_ROAD_ROLL);  // ~3.6 m/s^2
  const float curvature_factor = get_curvature_factor(speed, HONDA_E4_ANGLE_PARAMS);
  return get_angle_from_curvature(MAX_LATERAL_ACCEL / (speed * speed), curvature_factor, HONDA_E4_ANGLE_PARAMS) * 10.0f;
}
