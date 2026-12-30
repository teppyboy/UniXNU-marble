// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>

struct MwRegister { unsigned offset, value; };
static constexpr MwRegister mwProducer[] = {
    {8,0},{12,0},{16,0x44},{20,1},{32,0},{36,0},{52,0},{56,0},{60,4},{64,0}
};
static constexpr MwRegister mwConsumer[] = {
    {8,0},{16,0x2800c4},{20,0xb},{24,0xff000000},{36,0},{44,0},{56,0},{64,0}
};
// IPA v5.1 vendor ipa_cfg_qtime and ipa3_cfg_ep_holb. The AP WAN
// consumer uses generator 1 (1 ms) with a 31 ms head-of-line timeout.
static constexpr unsigned MwTimestamp=14u|(1u<<7)|(14u<<8)|(24u<<16);
static constexpr unsigned MwGranularity=3u|(4u<<3)|(5u<<6)|(5u<<9);
static constexpr MwRegister mwHolb[]={{0x2c,0},{0x30,(1u<<8)|31u},{0x2c,1},{0x2c,1}};

// Count only the registers programmed by the SM7475 IPA 5.1 worker.
static inline bool mwTransportReady(const volatile uint32_t *wan, const volatile uint32_t *timers) {
    if (!wan || !timers) return false;
    constexpr unsigned base = sizeof(mwProducer)/sizeof(*mwProducer) + sizeof(mwConsumer)/sizeof(*mwConsumer);
    constexpr unsigned extra = sizeof(mwHolb)/sizeof(*mwHolb);
    return wan[1]==5 && !wan[2] && wan[3]==base+(timers[0]?extra:0) &&
        (!timers[0] || (timers[7] && timers[11])) && wan[7]==2 && wan[8]==2;
}
