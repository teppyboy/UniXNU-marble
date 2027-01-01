// SPDX-License-Identifier: BSD-2-Clause-Patent
// Graph start retry bound and command failure status recording.
#pragma once
#include <sys/errno.h>
#include <stdint.h>
namespace marble_audio_retry {
constexpr unsigned kGraphStartAttempts = 2;
// A command that never produced a reply must not leave the recorded status
// at zero, or the failure stage reports error=0.
inline uint32_t commandFailureStatus(bool sent) { return uint32_t(sent ? ETIMEDOUT : ENXIO); }
inline bool retryGraphStart(unsigned attempt, bool ok) {
    return !ok && attempt + 1 < kGraphStartAttempts;
}
}
