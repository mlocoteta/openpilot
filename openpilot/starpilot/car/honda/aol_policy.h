#pragma once

#include "selfdrive/pandad/aol_protocol.h"

inline bool honda_aol_param(uint16_t param) {
  return (param == 34U) || (param == 35U) || (param == 163U);
}

inline constexpr AolSafetyProfile HONDA_AOL_PROFILE{20U, honda_aol_param, false};


// A Bosch angle car's word also carries the angle bit (4096) and its angle profile in bits 15:13 + 8 (opendbc
// angle_profiles.angle_param_mask); panda masks them, so does this check (11-24: unmasked, every Bosch angle car was refused here).
// The profile's bit 3 is param bit 8 (256), an angle bit only with the angle bit set (opendbc honda.h
// honda_param_without_angle): without it, 256 stays (the Nidec Odyssey TWN words 260 / 804).
inline uint16_t honda_param_without_angle(uint16_t param_raw) {
  const uint16_t mask = ((param_raw & 0x1000U) != 0U) ? 0xF100U : 0xF000U;
  return param_raw & static_cast<uint16_t>(~mask);
}

inline bool honda_stock_aol_param(uint16_t param_raw) {
  const uint16_t param = honda_param_without_angle(param_raw);
  return (param == 0U) || (param == 1U) || (param == 8U) || (param == 9U) || (param == 10U) || (param == 11U) || (param == 16U) || (param == 17U) || (param == 80U) || (param == 81U) || (param == 512U) || (param == 513U) ||
         (param == 1058U) || (param == 1059U) || (param == 1570U) || (param == 1571U) || (param == 2082U) || (param == 2083U) || (param == 2211U);
}

// Clarity angle mode's panda bit (4096, opendbc honda.h HONDA_PARAM_ANGLE) only tightens 0xE4: 544 | 4096 is the same
// AOL configuration (11-21: the owner's pedal Clarity in angle mode reports 4640). Panda checks the bit against its mode.
// A Nidec angle-profile car also carries its profile in bits 15:13, which panda masks out of the Nidec word as it does on
// Bosch (12-01: the Fit, profile 7, reports 4 | 4096 | 7 << 13 = 61444; masking only 4096 refused it, so pandad never
// published aolSafetyWire and selfdrived raised commIssue from boot, Biscuit-Labs#149).
inline bool honda_nidec_aol_param(uint16_t param_raw) {
  // accord-combined: without the angle bit, bit 15 is the 9G Torque Interceptor (honda_ti.h): only its exact pedal AOL
  // word 548 | 32768 = 33316 (as on accord-ti-7.1.0); with the angle bit it is an angle-profile bit (masked below)
  if (((param_raw & 0x1000U) == 0U) && ((param_raw & 0x8000U) != 0U)) {
    return param_raw == 33316U;
  }
  const uint16_t param = honda_param_without_angle(param_raw);
  return (param == 0U) || (param == 4U) || (param == 260U) || (param == 544U) || (param == 548U) || (param == 804U);
}

inline constexpr AolSafetyProfile HONDA_STOCK_AOL_PROFILE{20U, honda_stock_aol_param, true};
inline constexpr AolSafetyProfile HONDA_NIDEC_AOL_PROFILE{1U, honda_nidec_aol_param, true};
