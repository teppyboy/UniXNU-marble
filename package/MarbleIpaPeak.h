// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>
// ipa_qmi_service_v01.c, ipa_bw_change_ind_msg_v01_ei. Units are kbit/s.
// Android shares IPA_PM_GROUP_MODEM between embedded and tethered clients.
struct MarbleIpaPeak { uint32_t up,down; };
static inline bool marbleIpaPeakRead(const uint8_t *p,unsigned n,MarbleIpaPeak &out) {
    MarbleIpaPeak value={};
    unsigned seen=0;
    for (unsigned i=0;i<n;) {
        if (n-i<3) return false;
        const unsigned t=p[i],len=p[i+1]|unsigned(p[i+2])<<8;
        i+=3;
        if (len>n-i) return false;
        if (t==0x10 || t==0x11) {
            const unsigned mask=1u<<(t-0x10);
            if (len!=4 || (seen&mask)) return false;
            seen|=mask;
            uint32_t rate=0;
            __builtin_memcpy(&rate,p+i,4);
            if (t==0x10) value.up=rate;
            else value.down=rate;
        }
        i+=len;
    }
    if (!seen) return false;
    out=value;
    return true;
}
