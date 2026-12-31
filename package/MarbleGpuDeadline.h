// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>

// Fuxi gpuDeadline, using the measured TE period. Marble's swap ABI has
// no verified requested-time field, so target the next hardware refresh.
static inline uint64_t marble_gpu_deadline(uint64_t now, uint64_t edge, uint64_t period, uint64_t lead)
{
    if (!edge || edge > now || !period || lead >= period || (now - edge) / period >= 4) return 0;
    const uint64_t remaining = period - (now - edge) % period;
    return remaining <= lead ? now : now + (remaining - lead);
}
