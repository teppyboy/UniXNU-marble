// SPDX-License-Identifier: BSD-2-Clause-Patent
// Host checks for receiver route switching, microphone publish gating and
// the bounded graph-start retry/status logic.
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "audio/MarbleAudioGate.h"
#include "audio/MarbleAudioRetry.h"
#include "audio/MarbleVoiceReceiver.h"

struct MockIo {
    unsigned routeValue = 0;
    uint16_t reg[2][6] = {};
    unsigned selects = 0, gains = 0;
    bool read(unsigned ch, unsigned r, uint16_t &out) {
        if (ch > 1 || r > 5) return false;
        out = reg[ch][r];
        return true;
    }
    unsigned route() { return routeValue; }
    bool gain(uint16_t value) { ++gains; reg[0][5] = value; return true; }
    void select(bool use) { ++selects; routeValue = use ? 3 : 0; }
};

static void initMuted(MockIo &io) {
    memset(&io, 0, sizeof io);
    for (unsigned ch = 0; ch < 2; ++ch) {
        io.reg[ch][4] = 3; // powered down
        io.reg[ch][5] = uint16_t(marble_voice::kMusicGain | marble_voice::kMute);
    }
}

int main(void) {
    // Route switching requires a low switch, muted amps and the stock gain.
    uint32_t stats[8] = {};
    MockIo io;
    initMuted(io);
    assert(marble_voice::receiverSwitchTest(io, stats));
    assert(stats[7] == 1 && stats[1] == 1 && stats[2] == 1 && stats[3] == 1);
    assert(io.selects == 2 && io.routeValue == 0);
    assert(io.reg[0][5] == (marble_voice::kMusicGain | marble_voice::kMute));
    assert(io.reg[1][5] == (marble_voice::kMusicGain | marble_voice::kMute));

    // Already on the receiver route: refuse to switch.
    uint32_t again[8] = {};
    MockIo high;
    initMuted(high);
    high.routeValue = 3;
    assert(!marble_voice::receiverSwitchTest(high, again));
    assert(again[0] == 1 && again[1] == 0);

    // Unmuted amp: refuse before touching the route pin.
    uint32_t unmutedStats[8] = {};
    MockIo unmuted;
    initMuted(unmuted);
    unmuted.reg[1][5] &= ~marble_voice::kMute;
    assert(!marble_voice::receiverSwitchTest(unmuted, unmutedStats));
    assert(unmuted.selects == 0 && unmutedStats[0] == 1);

    // Mic publish gating: stage bound, DSP up, not stopping, no call owner.
    using marble_audio_gate::MicGate;
    assert(marble_audio_gate::canPublishMic(MicGate{98, true, false, false}));
    assert(marble_audio_gate::canPublishMic(MicGate{64, true, false, false}));
    assert(!marble_audio_gate::canPublishMic(MicGate{63, true, false, false}));
    assert(!marble_audio_gate::canPublishMic(MicGate{99, true, false, false}));
    assert(!marble_audio_gate::canPublishMic(MicGate{98, false, false, false}));
    assert(!marble_audio_gate::canPublishMic(MicGate{98, true, true, false}));
    assert(!marble_audio_gate::canPublishMic(MicGate{98, true, false, true}));

    // Graph start retry: two bounded attempts, non-zero failure status.
    assert(marble_audio_retry::kGraphStartAttempts == 2);
    assert(marble_audio_retry::retryGraphStart(0, false));
    assert(!marble_audio_retry::retryGraphStart(1, false));
    assert(!marble_audio_retry::retryGraphStart(0, true));
    assert(marble_audio_retry::commandFailureStatus(true) != 0);
    assert(marble_audio_retry::commandFailureStatus(false) != 0);
    puts("PASS: receiver route gating, mic publish gating and graph-start retry");
    return 0;
}
