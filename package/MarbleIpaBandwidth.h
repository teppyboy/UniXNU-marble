#pragma once
#include <stdint.h>

// Waipio ipa_to_llcc, llcc_to_ebi1, appss_to_ipa. Units are ICC kB/s.
struct MarbleIpaBw { uint32_t average, ddrPeak, cfgPeak; };
static constexpr MarbleIpaBw marbleIpaBw[] = {
    {0,0,0}, {590000,1900000,76800}, {1200000,2800000,150000},
    {2400000,5500000,400000}, {3600000,5500000,400000}
};
static inline unsigned marbleIpaRateTier(uint64_t mbps) {
    return mbps >= 8000 ? 4 : mbps >= 4000 ? 3 : mbps >= 2000 ? 2 : 1;
}
// IPA v5.0+ controller rates, in kHz. clk-rpmh uses the CMD DB divisor.
static inline unsigned marbleIpaClock(unsigned tier,unsigned unit) {
    static const unsigned rates[]={0,120000,240000,500000,600000};
    if (!unit || !tier || tier>4) return 1;
    unsigned y=rates[tier]/unit;
    return !y ? 1 : (y>0x3fff ? 0x3fff : y);
}
static inline unsigned marbleIpaTier(uint64_t bytes, unsigned ms) {
    if (!ms) return 0;
    const uint64_t mbps = bytes * 8 / (1000ull * ms);
    return marbleIpaRateTier(mbps);
}
// One owner on the modem worker. The Q6 indication can arrive between
// throughput samples. Raise immediately, keep measured demand until the
// next sample and never keep a stale peak alive after traffic stops.
struct MarbleIpaDemand {
    uint32_t lastTraffic, observed;
    unsigned measured, requested;
    bool update(uint32_t now,uint32_t bytes,unsigned peakMbps,unsigned sample) {
        if (bytes!=observed) { observed=bytes; lastTraffic=now; }
        if (sample) measured=sample;
        const unsigned hint=marbleIpaRateTier(peakMbps);
        const unsigned target=now-lastTraffic>=2000 ? 0 : (measured>hint ? measured : hint);
        if (target==requested || (!sample && target<requested && target)) return false;
        requested=target;
        return true;
    }
};
// bcm-voter.c scales average across channels and peak across bus width.
static inline uint32_t marbleIpaUnits(uint32_t rate, unsigned width, unsigned divisor, unsigned unit) {
    if (!rate || !width || !divisor || !unit) return 0;
    const uint64_t n = uint64_t(rate) * width / divisor * 1000 / unit;
    return n > 0x3fff ? 0x3fff : n ? uint32_t(n) : 1;
}
static inline uint32_t marbleIpaVote(unsigned i, unsigned tier, unsigned width, unsigned unit,
                                     uint32_t cpuPeak) {
    const auto &bw = marbleIpaBw[tier];
    uint32_t x=0, y=0;
    switch (i) {
    case 0: case 1: // SH0 and MC0, four channels each
        x = cpuPeak + marbleIpaUnits(bw.average,width,i ? 16 : 64,unit);
        y = i ? marbleIpaUnits(bw.ddrPeak,width,4,unit) : 0;
        if (y < cpuPeak) y = cpuPeak;
        if (x > 0x3fff) x = 0x3fff;
        break;
    case 2: y = tier ? 8u : cpuPeak; break; // ACV
    case 3: case 4: // SN3 and SN0
        x = marbleIpaUnits(bw.average,width,16,unit);
        if (!tier && i==4) x=y=1; // SN0 keepalive
        break;
    case 5: y = bw.cfgPeak ? 1 : 0; break; // SH1
    case 7: y = marbleIpaClock(tier,unit); break; // IP0
    case 6: y = 1; x = tier ? 0 : 1; break; // CN0 keepalive
    }
    return (x || y) ? (1u<<29) | (x<<14) | y : 0;
}
