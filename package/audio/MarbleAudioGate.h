// SPDX-License-Identifier: BSD-2-Clause-Patent
// Publish gating for the native microphone endpoint. Capture itself still
// verifies the live route (vgWithMics) on every session; this gate only
// decides whether audiomxd may see the endpoint.
#pragma once
#include "MarbleRadioStage.h"
namespace marble_audio_gate {
struct MicGate {
    unsigned stage;
    bool up, stopping, callActive;
};
inline bool canPublishMic(const MicGate &g) {
    if (!g.up || g.stopping || g.callActive) return false;
    return g.stage >= 64 && g.stage <= kLastIpaStage;
}
}
