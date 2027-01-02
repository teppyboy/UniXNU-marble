// SPDX-License-Identifier: BSD-2-Clause-Patent
// Host checks for Apple80211 6 GHz channel mapping and power reporting.
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "MarbleWifiChannel.h"
#include "MarbleWifi.h"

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
    // RSN parsing: WPA2-PSK, WPA3-SAE, transition mode, and GCMP-256.
    auto rsn = [](uint8_t pairwise, uint8_t akm, uint8_t *out) -> unsigned {
        const uint8_t body[] = {1, 0, 0x00, 0x0f, 0xac, 4, 1, 0, 0x00, 0x0f, 0xac, pairwise, 1, 0, 0x00, 0x0f, 0xac, akm, 0, 0};
        out[0] = 48; out[1] = sizeof body; memcpy(out + 2, body, sizeof body); return 2 + sizeof body;
    };
    uint8_t ies[64];
    unsigned len = rsn(4, 2, ies);
    auto sec = marble_wifi::parseSecurity(ies, len);
    assert(sec.auth == marble_wifi::kAuthWpa2Psk && sec.cipher == marble_wifi::kCipherAesCcm);
    len = rsn(4, 8, ies); sec = marble_wifi::parseSecurity(ies, len);
    assert(sec.auth == marble_wifi::kAuthWpa3Sae && sec.cipher == marble_wifi::kCipherAesCcm);
    len = rsn(9, 8, ies); sec = marble_wifi::parseSecurity(ies, len);
    assert(sec.auth == marble_wifi::kAuthWpa3Sae && sec.cipher == marble_wifi::kCipherAesGcm256);
    const uint8_t transition[] = {48, 24, 1, 0, 0x00, 0x0f, 0xac, 4, 1, 0, 0x00, 0x0f, 0xac, 4, 2, 0, 0x00, 0x0f, 0xac, 2, 0x00, 0x0f, 0xac, 8, 0, 0};
    sec = marble_wifi::parseSecurity(transition, sizeof transition);
    assert(sec.auth == marble_wifi::kAuthWpa2Psk && sec.cipher == marble_wifi::kCipherAesCcm);
    // Country codes normalize and reject non-alpha2 input.
    char cc[3] = {};
    assert(marble_wifi::normalizeCountry("vn", 2, cc) && !strcmp(cc, "VN"));
    assert(marble_wifi::normalizeCountry("VN\0", 3, cc) && !strcmp(cc, "VN"));
    assert(marble_wifi::normalizeCountry("00", 2, cc) && !strcmp(cc, "00"));
    assert(!marble_wifi::normalizeCountry("V1", 2, cc));
    assert(!marble_wifi::normalizeCountry("V", 1, cc));
    puts("PASS: 6 GHz channel mapping, radio power reporting, RSN security and country normalization");
    return 0;
}
