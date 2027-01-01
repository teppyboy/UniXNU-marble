// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stddef.h>
#include <stdint.h>
#include "MarbleGsi.h"
#include "QcomModemWdsSession.h"
#include "coachz_ipa_modem_proto.h"

// IPA 5.1 local DL aggregation is downstream of WDA. A 62 KiB soft limit
// plus one full QMAP frame fits in each slot with a trailing guard.
enum { MwTxCount=32, MwRxCount=48, MwTxBase=0x10000, MwRxBase=0x90000,
       MwTxStride=16384, MwRxStride=65536, MwRxBytes=MwRxStride-1, MwGuard=0xa5,
       MwArena=MwRxBase+MwRxCount*MwRxStride, MwIova=0x20000000, MwMtu=1500 };
static_assert(MwRxCount<256 && MwTxCount<256 && MwRxBytes>=62*1024+MwMtu+8,"WAN depth");
static_assert(MwTxBase+MwTxCount*MwTxStride<=MwRxBase && MwArena<=0x400000,"WAN layout");
#include "MarbleWanRegisters.h"
static inline uint32_t mwDivider(uint32_t prior,bool enable) {
    return (prior&0x1ffu)|(enable?(1u<<31):0u);
}
static inline unsigned mwOffset(bool tx,uint64_t ordinal) {
    return tx ? MwTxBase+MwTxStride*(ordinal%MwTxCount) :
                MwRxBase+MwRxStride*(ordinal%MwRxCount);
}
static inline unsigned mwRing(unsigned base,uint64_t ordinal) {
    return base+16*(ordinal%256);
}
static inline bool mwReady(const volatile uint32_t *v) {
    // SET and GET must agree. SM7475 reports 63 for both single QMAP and multi-datagram MAPv5.
    return v && v[10] && !v[2] && !v[3] && !v[9] && v[12]==0x1ef &&
        v[4]==2 && (v[5]==5 || v[5]==9) && v[6]==v[5] && v[7]==v[16] && v[8]==v[17] &&
        v[13]==2 && v[14]==v[5] && v[15]==v[5] && v[16]>=1 && v[16]<=63 && v[17] && v[17]<=64844 &&
        (v[16]==1 || (v[14]==9 && v[17]==63) || v[17]>=MwMtu+4) &&
        v[18]>=1 && v[18]<=32 && v[19]>=MwMtu+4 && v[19]<=MwTxStride;
}
static inline bool mwCompletion(const MarbleGsiRing &r,const uint32_t *ev,uint64_t next) {
    return ev && ev[0]==mwRing(r.transfer[2],next) && !ev[1] &&
        (ev[2]>>24)==2 && (ev[3]>>24)==r.channel &&
        (r.tx || (ev[2]&0xffff));
}
static inline unsigned qm_ip_packet_family(const uint8_t *ip,size_t n) {
    if (!ip || n<20 || n>MwMtu) return 0;
    unsigned v=ip[0]>>4;
    if (v==4 && (ip[0]&15)>=5 && size_t(ip[0]&15)*4<=n &&
        ((size_t(ip[2])<<8)|ip[3])==n) return 4;
    if (v==6 && n>=40 && ((size_t(ip[4])<<8)|ip[5])+40==n) return 6;
    return 0;
}
struct QmQmapFrame { unsigned command,mux; const uint8_t *data; size_t bytes; unsigned family; bool checksum; };
// Only claim a verified transport checksum for unfragmented, direct TCP/UDP.
// Leave IPv4 header checks, options, extension chains and tunnels to XNU.
static inline bool mwVerifiedTransport(const uint8_t *ip, unsigned n, unsigned family) {
    const unsigned h=family==4?20:40;
    if (n<h+8 || (family!=4 && family!=6)) return false;
    if (family==4 && (ip[0]!=0x45 || (ip[6]&0x3f) || ip[7])) return false;
    const unsigned proto=ip[family==4?9:6];
    const auto *l4=ip+h;
    if (proto==6) return n>=h+20 && (l4[12]>>4)>=5 && h+4u*(l4[12]>>4)<=n;
    return proto==17 && (unsigned(l4[4])<<8 | l4[5])==n-h && (l4[6] || l4[7]);
}
// DCM's dedicated IMS bearer is owned by MPSS. Never count a frame as an
// ordinary PDP delivery. A mux number alone is insufficient to identify it.
template<class Pdp> static inline bool mwDedicatedIms(const QmQmapFrame &f,const Pdp &p,
        uint64_t wanEpoch,uint64_t imsEpoch,unsigned local,unsigned node,unsigned port) {
    const auto &s=p.wds;
    const auto &net=s.settings;
    constexpr unsigned needed=QmWdsIpFamily|QmWdsV6Address|QmWdsMtu;
    return f.mux==5 && !f.command && f.family==6 && f.data && f.bytes<=net.mtu &&
        qm_ip_packet_family(f.data,f.bytes)==6 && net.mtu>=1280 && net.mtu<=MwMtu &&
        wanEpoch && wanEpoch==imsEpoch && imsEpoch==s.epoch &&
        p.accepted && p.indicated && !p.failure && !p.closing && !p.completed &&
        !p.slot_index && p.ip_family==6 && p.requester_node==node &&
        local && port && s.local==local && s.node==node && s.port==port &&
        s.config.mux_id==5 && s.config.subscription==1 && s.bound==1 &&
        s.config.ip_family==6 && s.config.endpoint_type==4 && s.config.interface_number==1 &&
        s.phase==QmWdsSessionActive && s.ready && s.started && s.handle && s.handle!=UINT32_MAX &&
        s.connection==2 && !s.result && !s.failed && !s.uncertain && !s.pending &&
        !s.stop_attempted && !s.stopped && net.family==6 && (net.present&needed)==needed;
}
enum { QmQmapDone=1 };
static inline int qm_qmap_next(const uint8_t *p,size_t n,size_t *off,QmQmapFrame *f) {
    if (!p || !off || !f || n>MwRxBytes || *off>n) return -1;
    if (*off==n) return QmQmapDone;
    const auto *q=p+*off;
    const auto pkt=cim_ingress_next(q,(uint32_t)(n-*off),0);
    if (!pkt.consumed || !pkt.ip_len) return -1;
    // MAPv5 checksum metadata is outside pkt_len. No chained or RSC headers.
    const unsigned ext=(q[0]&0x40)?4u:0u;
    if (ext && (pkt.command || n-*off<pkt.consumed+ext || q[4]!=4)) return -1;
    const auto *ip=q+pkt.ip_offset+ext;
    const unsigned family=qm_ip_packet_family(ip,pkt.ip_len);
    if (!pkt.command && !family) return -1;
    *f={(unsigned)pkt.command,pkt.mux_id,ip,pkt.ip_len,family,
        ext && (q[5]&0x80) && mwVerifiedTransport(ip,pkt.ip_len,family)};
    *off+=pkt.consumed+ext;
    return 0;
}
#include "MarbleQmapBatch.h"
