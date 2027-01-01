// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>

// IPA EP2 splits a host transfer before routing individual QMAP packets.
// This does not change the format negotiated with MPSS. rmnet_map_add_map_header
// includes the zero padding in the big-endian length but not in the IP packet.
static inline unsigned marbleQmapAppend(uint8_t *out, unsigned room, unsigned mux,
                                         const uint8_t *ip, unsigned bytes, bool v5=false) {
    if (!out || !ip || !bytes || bytes>1500 || !mux || mux>4) return 0;
    const unsigned len=(bytes+3u)&~3u;
    const unsigned hdr=v5?8u:4u;
    if (room<len+hdr) return 0;
    out[0]=uint8_t((len-bytes)|(v5?0x40u:0u));
    // Android rmnet_map_v5_checksum_uplink_packet software checksum path.
    if (v5) { out[4]=4; out[5]=out[6]=out[7]=0; }
    out[1]=uint8_t(mux);
    out[2]=uint8_t(len>>8);
    out[3]=uint8_t(len);
    __builtin_memcpy(out+hdr,ip,bytes);
    __builtin_memset(out+hdr+bytes,0,len-bytes);
    return len+hdr;
}
