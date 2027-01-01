// SPDX-License-Identifier: BSD-2-Clause-Patent
// Pure Apple80211 channel/band mapping and radio power reporting.
#pragma once
#include <stdint.h>
namespace marble_wifi {
constexpr uint32_t kSixGhzMin = 5925;
// Apple80211 channel flags: 0x8 2.4 GHz, 0x10 5 GHz, 0x2000 6 GHz.
inline uint32_t channelToMhz(uint32_t flags, uint32_t channel) {
    if (flags & 0x2000u) return channel >= 1 && channel <= 233 ? 5950u + 5u * channel : 0;
    if ((flags & 0x08u) || (!(flags & 0x10u) && channel >= 1 && channel <= 13))
        return channel >= 1 && channel <= 13 ? 2407u + 5u * channel : 0;
    if ((flags & 0x10u) || (channel >= 36 && channel <= 165))
        return channel >= 36 && channel <= 165 ? 5000u + 5u * channel : 0;
    return 0;
}
inline void mhzToChannel(uint32_t mhz, uint32_t &channel, uint32_t &flags) {
    if (mhz >= kSixGhzMin) { channel = (mhz - 5950u) / 5u; flags = 0x2u | 0x2000u; }
    else if (mhz >= 4900) { channel = (mhz - 5000u) / 5u; flags = 0x2u | 0x10u; }
    else { channel = mhz == 2484 ? 14 : (mhz - 2407u) / 5u; flags = 0x2u | 0x08u; }
}
// APPLE80211_IOC_POWER reports the radio state, not just the request.
inline uint32_t reportedPower(bool requested, uint32_t radioState, uint32_t offState) {
    return requested && radioState != offState ? 1u : 0u;
}
}
