// SPDX-License-Identifier: BSD-2-Clause-Patent
// Shared kernel power-mode and display refresh-cap flags.
#ifndef MARBLE_POWER_MODE_H
#define MARBLE_POWER_MODE_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

extern volatile uint32_t marble_low_power_mode;
extern volatile uint32_t marble_limit_frame_rate;

#ifdef __cplusplus
}
#endif

#endif /* MARBLE_POWER_MODE_H */
