// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>

struct MwRegister { unsigned offset, value; };
// Waipio qxm_ipa_qos, qnoc-qos.c QOSGEN_MAINCTL_LO. Only the IPA
// initiator is touched. Keep unrelated QoS policy and reserved bits.
static constexpr uint32_t mwIpaQos(uint32_t prior) {
    return (prior & ~((1u<<24)|(7u<<4)|(1u<<3))) | (2u<<4) | (1u<<3);
}
// IPA 5.1 Q6_WAN_CONS is EP21. Route exceptions only, suppress ordinary status.
// rmnet_ipa.c setup_apps_wan_prod_pipes, checksum metadata disabled.
// Big-endian QMAP length at byte 2, four-byte padding, IPA_QCMAP DEAGGR.
static constexpr unsigned MwUlDeaggr=2u|(6u<<2);
static constexpr MwRegister mwProducer[] = {
    {8,0},{12,0},{16,0x200044},{20,0x80b},{32,0},{36,MwUlDeaggr},{52,0},{56,0},{60,4},{64,1u|(21u<<1)|(1u<<9)}
};
// dataipa ipa_dp.c WAN: GENERIC, 62 KiB soft limit with room for the last full frame, 5 x 100 us, SW EOF.
// The IPA groups ordinary QMAP frames after modem delivery.
static constexpr unsigned MwDlAggr=1u|(4u<<2)|(62u<<5)|(5u<<12)|(63u<<17)|(1u<<23);
static constexpr MwRegister mwConsumer[] = {
    {8,0},{16,0x2800c4},{20,0xb},{24,0xff000000},{36,0},{44,0},{56,0},{64,0},{0x68,1} // IPA 5.1 DL TX instance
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
