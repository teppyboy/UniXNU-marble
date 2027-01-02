// SPDX-License-Identifier: BSD-2-Clause-Patent
// Host checks for Apple80211 6 GHz channel mapping and power reporting.
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include "MarbleWifiChannel.h"

int main(void) {
    using namespace marble_wifi;
    // 2.4 GHz, 5 GHz and 6 GHz round trips.
    uint32_t ch = 0, flags = 0;
    mhzToChannel(2412, ch, flags);
    assert(ch == 1 && (flags & 0x08) && channelToMhz(flags, ch) == 2412);
    mhzToChannel(5180, ch, flags);
    assert(ch == 36 && (flags & 0x10) && channelToMhz(flags, ch) == 5180);
    mhzToChannel(5500, ch, flags);
    assert(ch == 100 && (flags & 0x10) && channelToMhz(flags, ch) == 5500);
    mhzToChannel(5885, ch, flags);
    assert(ch == 177 && (flags & 0x10) && channelToMhz(flags, ch) == 5885);
    assert(channelToMhz(0x10, 178) == 0);
    mhzToChannel(5955, ch, flags);
    assert(ch == 1 && (flags & 0x2000) && channelToMhz(flags, ch) == 5955);
    mhzToChannel(6115, ch, flags);
    assert(ch == 33 && (flags & 0x2000) && channelToMhz(flags, ch) == 6115);
    // 6 GHz channels are no longer rejected as unsupported.
    assert(channelToMhz(0x2000, 1) == 5955);
    assert(channelToMhz(0x2000, 233) == 7115);
    assert(channelToMhz(0x2000, 0) == 0);
    assert(channelToMhz(0x2000, 234) == 0);
    // Power reports the radio state, not just the request.
    assert(reportedPower(true, 6, 0) == 1);
    assert(reportedPower(true, 0, 0) == 0);
    assert(reportedPower(false, 6, 0) == 0);
    puts("PASS: 6 GHz channel mapping and radio power reporting");
    return 0;
}
