// SPDX-License-Identifier: BSD-2-Clause-Patent
// All WAN DMA and callbacks run on the MPSS worker outside bb_lock. Fatal
// errors retire publication. DMA memory remains pinned until cold reset.
struct MwPipe { uint64_t produced,reclaimed; };
struct {
    MwPipe tx,rx;
    unsigned protocol;
    uint64_t epoch;
    uint32_t deadline,lastCheck;
    bool published;
    int error;
    unsigned highRx,highTx,ipBytes;
    uint64_t waitMax,drainMax;
    uint32_t rxVerified,rx_bad,rx_packets,txBytes,aggregates,maxBatch,txPackets,txAggregates;
    decltype(gDataReceiver) receiver;
} baseband;

static bool mwControl() {
    return xiguaAdmitted && xiguaOwner && gBasebandConfigured && ipaDma.owner &&
        native_ipa_dma[6]==MwArena && native_ipa_gsi[0]==3 &&
        native_ipa_ap[0]==6 && !native_ipa_ap[11] && !native_ipa_ap[12] &&
        native_ipa_notify[7] && !native_ipa_publish[11] && ipaFilters.count &&
        unsigned(native_ipa_notify[4])==ipaFilters.generation &&
        unsigned(native_ipa_publish[10])==ipaFilters.generation &&
        mwReady(native_xigua_data) && (!baseband.protocol || baseband.protocol==native_xigua_data[14]) && !(gSlave&kFatal);
}
static int baseband_admit(unsigned) {
    return !baseband.error && baseband.epoch==xiguaEpoch && mwControl()?0:ENETDOWN;
}
// XiguaModemBaseband.inc, lines 152-161, with dedicated IMS accounting.
static int baseband_input(const uint8_t *data,unsigned bytes){
    if(!baseband.published||!baseband.receiver||baseband_admit(1))return 0;
    size_t offset=0;QmQmapFrame frame={};int rc;
    while((rc=qm_qmap_next(data,bytes,&offset,&frame))==0){
        if(frame.command) continue;
        if(frame.mux==5 && mwDedicatedIms(frame,marbleIms::imsdcm_pdp[0],baseband.epoch,
               marbleIms::imsdcm_packet_epoch(),marbleIms::tftp.ports.current,
               radioPeers[3].node,radioPeers[3].port)) {
            native_xigua_ims_excluded=native_xigua_ims_excluded+1;
            continue;
        }
        if(frame.mux<1||frame.mux>4||frame.bytes>1500){++baseband.rx_bad;continue;}
        const bool verified=baseband.protocol==9 && frame.checksum;
        if (verified) ++baseband.rxVerified;
        baseband.receiver(frame.mux,frame.data,(uint32_t)frame.bytes,frame.family,verified);
        baseband.ipBytes+=frame.bytes;
        ++baseband.rx_packets;
    }
    if(rc!=QmQmapDone)++baseband.rx_bad;return 0;
}

// Xigua's normal PDP input rejects everything outside mux 1..4. Classify
// rejected transfers separately, without copying packet contents. A valid
// IMS-only transport must never reach an ordinary PDP interface.
static void mwRejected(const uint8_t *buf,unsigned n) {
    auto *s=native_xigua_ingress;
    s[0]=s[0]+1;
    size_t pos=0;
    QmQmapFrame f={};
    while (pos<n) {
        if (qm_qmap_next(buf,n,&pos,&f)) {
            s[1]=s[1]+1;
            if (n-pos>=4 && (buf[pos]&0x40)) s[2]=s[2]+1;
            if (n-pos>=4 && buf[pos+1]==5) s[3]=s[3]+1;
            return;
        }
        const unsigned j=f.command?4u:(f.mux==5? (f.family==6?5u:6u):7u);
        if (j!=7 || f.mux<1 || f.mux>4) s[j]=s[j]+1;
    }
}

static uint8_t *mwBuffer(uint32_t offset) {
    return static_cast<uint8_t *>(ipaDma.owner->getBytesNoCopy())+offset;
}
static int mwProgram(const MarbleGsiRing &r,const MwRegister *regs,unsigned count) {
    auto *v=native_xigua_wan;
    const unsigned ep=0x1000+128*r.endpoint;
    if (marble_gsi_state(rd(ipaGsi,r.ch_context))!=1 ||
        marble_gsi_state(rd(ipaGsi,r.ev_context))!=1 ||
        rd(ipaGsi,r.ch_context+8)!=r.transfer[2] ||
        rd(ipaGsi,r.ev_context+8)!=r.completion[2] ||
        rd(ipaGsi,r.ch_context+0x48)!=marble_gsi_qos(&r)) return EBUSY;
    for (unsigned i=0;i<count;++i) {
        const auto &op=regs[i];
        wr(ipaConfig,ep+op.offset,op.value);
        const unsigned got=rd(ipaConfig,ep+op.offset);
        if (got!=op.value) {
            v[4]=ep+op.offset;v[5]=op.value;v[6]=got;
            return EIO;
        }
        v[3]=v[3]+1;
    }
    return observeIpaAp()?EIO:0;
}
static int mwStartChannel(const MarbleGsiRing &r) {
    const uint32_t mask=rd(ipaGsi,0x25088),bit=1u<<r.channel;
    wr(ipaGsi,0x25088,mask&~1u);
    wr(ipaGsi,MGChClear,bit);
    wr(ipaGsi,MGChCmd,(1u<<24)|r.channel);
    bool ok=false;
    for (unsigned i=0;i<500;++i) {
        if ((rd(ipaGsi,0x25090)&bit) && marble_gsi_state(rd(ipaGsi,r.ch_context))==2) {
            ok=true;break;
        }
        IOSleep(1);
    }
    wr(ipaGsi,MGChClear,bit);
    wr(ipaGsi,0x25088,mask);
    if (!ok) return ETIMEDOUT;
    wr(ipaGsi,r.ch_db+4,0);
    return observeIpaAp() || rd(ipaGsi,r.ev_context+0x10)!=r.completion[2] ? EIO:0;
}
static void mwPostRx() {
    auto &p=baseband.rx;
    const auto &r=ipaRings[3];
    const uint64_t start=p.produced;
    while (p.produced-p.reclaimed<MwRxCount) {
        const unsigned off=mwOffset(false,p.produced);
        auto *slot=mwBuffer(off);
        auto *tre=reinterpret_cast<uint32_t *>(mwBuffer(mwRing(r.transfer[2]-MwIova,p.produced)));
        // RX memory is read-only to the CPU after initial handoff. mwDrain
        // invalidates the completed range and checks the guard before reuse.
        // Do not sweep all 64 KiB for every small packet or TCP ACK.
        if (p.produced<MwRxCount) {
            slot[MwRxBytes]=MwGuard;
            cleanToPoc(slot,MwRxStride);
        }
        tre[0]=MwIova+off;tre[1]=0;tre[2]=MwRxBytes;tre[3]=MGReceiveFlags;
        cleanToPoc(tre,16);++p.produced;
    }
    if (start!=p.produced) wr(ipaGsi,r.ch_db,mwRing(r.transfer[2],p.produced));
}
static int mwOpen() {
    auto *v=native_xigua_wan;
    auto &tx=ipaRings[2]; auto &rx=ipaRings[3];
    v[1]=1;
    if (tx.channel!=11 || tx.endpoint!=2 || tx.event!=2 || !tx.tx ||
        rx.channel!=1 || rx.endpoint!=23 || rx.event!=3 || rx.tx ||
        observeIpaAp()) return EINVAL;
    baseband.epoch=xiguaEpoch;
    baseband.protocol=native_xigua_data[14];
    MwRegister producer[sizeof mwProducer/sizeof *mwProducer];
    memcpy(producer,mwProducer,sizeof producer);
    if (baseband.protocol==9) for (auto &reg:producer) {
        if (reg.offset==8) reg.value=0xa; // checksum enabled, metadata word 1
        if (reg.offset==16) reg.value=0x200048;
    }
    int rc=mwProgram(tx,producer,sizeof producer/sizeof *producer);
    MwRegister consumer[sizeof mwConsumer/sizeof *mwConsumer];
    memcpy(consumer,mwConsumer,sizeof consumer);
    if (baseband.protocol==9) for (auto &reg:consumer) {
        if (reg.offset==8) reg.value=2;
        if (reg.offset==16) reg.value=0x2800c8;
    }
    const auto *d=native_xigua_data;
    IOLog("MarbleWAN dap=%u initial=%u set=%u/%u get=%u/%u ul=%u/%u error=%u\n",
          d[14],d[27],d[22],d[23],d[24],d[25],d[28],d[29],d[26]);
    if (native_xigua_timers[0] && native_xigua_timers[7])
        for (auto &reg:consumer) if (reg.offset==0x24) reg.value=MwDlAggr;
    if (!rc) rc=mwProgram(rx,consumer,sizeof consumer/sizeof *consumer);
    IOLog("MarbleWAN EP status=%x dl=%x aggr=%x deaggr=%x rc=%d WDA=%u/%u %u/%u\n",
          rd(ipaConfig,0x1140),rd(ipaConfig,0x1be8),rd(ipaConfig,0x1ba4),rd(ipaConfig,0x1124),rc,
          native_xigua_data[16],native_xigua_data[17],native_xigua_data[18],native_xigua_data[19]);
    if (!rc && native_xigua_timers[0]) {
        const unsigned ep=0x1000+128*rx.endpoint;
        auto *timer=native_xigua_timers;
        timer[8]=rd(ipaConfig,ep+0x30);
        rc=mwProgram(rx,mwHolb,sizeof mwHolb/sizeof *mwHolb);
        timer[9]=rd(ipaConfig,ep+0x30);timer[10]=rd(ipaConfig,ep+0x2c);
        timer[11]=!rc && timer[10]==1 && timer[9]==mwHolb[1].value;
        if (!timer[11]) return EIO;
    }
    if (rc) return rc;
    v[1]=2;
    rc=mwStartChannel(rx);
    v[7]=marble_gsi_state(rd(ipaGsi,rx.ch_context));
    if (rc) return rc;
    v[1]=3;
    rc=mwStartChannel(tx);
    v[8]=marble_gsi_state(rd(ipaGsi,tx.ch_context));
    if (rc) return rc;
    v[1]=4;
    if (baseband_admit(1)) return ENETDOWN;
    mwPostRx();
    v[1]=5;
    return 0;
}
extern "C" void marble_pdp_flush_rx(void);
static int mwDrainRing(bool tx) {
    auto &p=tx?baseband.tx:baseband.rx;
    const auto &r=ipaRings[tx?2:3];
    auto *v=native_xigua_wan;
    const unsigned rp=rd(ipaGsi,r.ev_context+0x10);
    if (rp==mwRing(r.completion[2],p.reclaimed)) return 0;
    if (rp<r.completion[2] || rp>=r.completion[2]+4096 || (rp&15)) return EIO;
    const unsigned depth=((rp-r.completion[2])/16-unsigned(p.reclaimed))&255u;
    if (!tx && depth>baseband.highRx) baseband.highRx=depth;
    while (rp!=mwRing(r.completion[2],p.reclaimed)) {
        if (p.reclaimed>=p.produced) return EOVERFLOW;
        auto *ev=reinterpret_cast<uint32_t *>(mwBuffer(mwRing(r.completion[2]-MwIova,p.reclaimed)));
        cleanToPoc(ev,16);
        for (unsigned i=0;i<4;++i) v[20+i]=ev[i];
        if (!mwCompletion(r,ev,p.reclaimed)) return EIO;
        if (!tx) {
            auto *slot=mwBuffer(mwOffset(false,p.reclaimed));
            const unsigned n=ev[2]&65535;
            if (n>MwRxBytes) return EOVERFLOW;
            cleanToPoc(slot,n); cleanToPoc(slot+MwRxBytes,1);
            if (slot[MwRxBytes]!=MwGuard) { v[24]=1;return EOVERFLOW; }
            v[18]=v[18]+n;v[19]=n;
            if (n>unsigned(v[25])) v[25]=n;
            if (baseband.published) {
                const auto before=baseband.rx_bad;
                const unsigned prior=baseband.rx_packets;
                baseband_input(slot,n);
                const unsigned batch=baseband.rx_packets-prior;
                if (batch>1) ++baseband.aggregates;
                if (batch>baseband.maxBatch) baseband.maxBatch=batch;
                if (before!=baseband.rx_bad) mwRejected(slot,n);
            }
            else v[26]=v[26]+1;
        }
        ++p.reclaimed;
        if (baseband.error) return baseband.error;
        if (!tx && p.produced-p.reclaimed<=MwRxCount-16) {
            wr(ipaGsi,r.ev_db,mwRing(r.completion[2],p.reclaimed-1));
            mwPostRx();
            marble_pdp_flush_rx();
        }
    }
    wr(ipaGsi,r.ev_db,mwRing(r.completion[2],p.reclaimed-1));
    if (tx) baseband.deadline=mft_ms()+3000;
    return 0;
}
static int mwDrain(bool tx) {
    const int rc=mwDrainRing(tx);
    if (!tx) marble_pdp_flush_rx();
    return rc;
}
// Adapted from UniXNU QcomSdx70Baseband e177c44, IPA 5.1 pipe 23.
/*
 * The GSI interrupt, as drivers/net/ipa/gsi.c: an event ring's interrupt (IEOB) is masked and cleared when it comes, the worker reads the
 * rings until they are empty, and then turns it on again. The descriptors follow gsi_trans.c: a received packet interrupts at once, a
 * sent one (BEI) within the moderation time.
 */
static constexpr uint32_t kMwRings = (1u << 2) | (1u << 3);
static volatile uint32_t mwIrqOn, mwIrqArmed, mwIrqEmpty;

static uint64_t mwIrqTime;
static void mwIsr(void *) {
    __atomic_store_n(&mwIrqTime,mach_absolute_time(),__ATOMIC_RELEASE);
    const uint32_t events = rd(ipaGsi, MGIeob) & kMwRings;
    wr(ipaGsi, MGTypeMask, 0);
    wr(ipaGsi, MGIeobMask, 0);
    wr(ipaGsi, MGIeobClear, events);
    native_xigua_wan_irq[events ? 0 : 1] = native_xigua_wan_irq[events ? 0 : 1] + 1;
    mwIrqEmpty = events ? 0 : mwIrqEmpty + 1;
    if (mwIrqEmpty > 100u) {   /* a line that stays up without an event: back to polling */
        if (armcpu_spi_mask) (void)armcpu_spi_mask(MGIntId, true);
        __atomic_store_n(&mwIrqOn, 0u, __ATOMIC_RELEASE);
    }
    __atomic_store_n(&mwIrqArmed, 0u, __ATOMIC_RELEASE);
    wake(kEvRx);
}

static bool mwInterrupts() { return __atomic_load_n(&mwIrqOn, __ATOMIC_ACQUIRE) != 0u; }

static void mwIrqAttach() {
    if (mwIrqOn || !armcpu_spi_attach || !armcpu_spi_mask) return;
    wr(ipaGsi, MGTypeMask, 0);
    wr(ipaGsi, MGIeobMask, 0);
    const int rc = armcpu_spi_attach(MGIntId, false, mwIsr, nullptr, nullptr, nullptr);
    native_xigua_wan_irq[2] = uint32_t(rc);
    IOLog("MarbleWAN IPA GSI interrupt %u attach rc=%d\n", MGIntId, rc);
    if (!rc) __atomic_store_n(&mwIrqOn, 1u, __ATOMIC_RELEASE);
}

/* Both rings are read: the next event interrupts. One that came meanwhile is latched and interrupts at once. */
static void mwIrqArm() {
    if (!mwInterrupts() || __atomic_load_n(&mwIrqArmed, __ATOMIC_ACQUIRE)) return;
    __atomic_store_n(&mwIrqArmed, 1u, __ATOMIC_RELEASE);
    wr(ipaGsi, MGIeobMask, kMwRings);
    wr(ipaGsi, MGTypeMask, MGTypeIeob);
}

static void mwIrqStop() {
    if (!__atomic_exchange_n(&mwIrqOn, 0u, __ATOMIC_ACQ_REL)) return;
    wr(ipaGsi, MGTypeMask, 0);
    wr(ipaGsi, MGIeobMask, 0);
    (void)armcpu_spi_mask(MGIntId, true);
}
static unsigned mwWaitMs() {
    if (!baseband.published || baseband.error || mwInterrupts()) return 50;
    return baseband.tx.produced != baseband.tx.reclaimed ? 1 : 5;
}
#include "MarbleIpaBandwidth.h"
extern "C" void marble_ipa_request_bw(unsigned);
static void mwPoll() {
    auto *v=native_xigua_wan;
    if (!v[0] || v[2]) return;
    if (!v[1]) {
        if (!mwControl() || gTxCount) return;
        if (!native_xigua_uim[3] &&
            !msSecondaryOnly(ms.sockets,ms.cards,native_xigua_uim,native_xigua_nas2[0])) return;
        baseband.error=mwOpen();
        if (!baseband.error) { mwIrqAttach(); ipaSubscribePeak(); }
    }
    const unsigned now=mft_ms();
    static uint32_t sampleAt, lastBytes;
    static MarbleIpaDemand demand={};
    if (!demand.measured) { sampleAt=demand.lastTraffic=now; demand.measured=1; }
    // WDS already samples the active embedded bearer. Pair each reply
    // with AP totals on the same worker, without adding any modem polls.
    static unsigned lastReply,statsReports;
    const auto *stats=native_xigua_packets;
    if (unsigned(stats[2])!=lastReply && statsReports<24) {
        lastReply=stats[2];
        ++statsReports;
        IOLog("MarbleWAN WDS rc=%d fields=%x rx=%u bytes=%u error=%u overflow=%u drop=%u host=%u bytes=%u\n",
              stats[3],stats[6],stats[8],stats[17],stats[10],stats[12],stats[14],
              baseband.rx_packets,baseband.ipBytes);
    }
    const uint32_t bytes=v[18]+baseband.txBytes, delta=bytes-lastBytes;
    unsigned sample=0;
    if (now-sampleAt>=250) {
        static unsigned reportAt,rxAt,reports,lastSummary;
        if (!reportAt) { reportAt=now; rxAt=v[18]; }
        if (now-reportAt>=1000) {
            const unsigned rx=v[18]-rxAt;
            // Slow transfers also need a serving band and queue timing.
            // Use a single RF request per ten seconds even for sustained load.
            if (rx>=128*1024) wanRadioSample(now);
            if (rx>=128*1024 && (reports<24 || now-lastSummary>=10000)) {
                lastSummary=now;
                ++reports;
                uint64_t waitNs=0,drainNs=0;
                absolutetime_to_nanoseconds(baseband.waitMax,&waitNs);
                absolutetime_to_nanoseconds(baseband.drainMax,&drainNs);
                IOLog("MarbleWAN load ms=%u bytes=%u highRX=%u/%u highTX=%u/%u errors=%u irqWaitUs=%u drainUs=%u\n",
                      now-reportAt,rx,baseband.highRx,MwRxCount,baseband.highTx,MwTxCount,baseband.rx_bad,
                      unsigned(waitNs/1000),unsigned(drainNs/1000));
            }
            baseband.waitMax=baseband.drainMax=0;
            reportAt=now; rxAt=v[18]; baseband.highRx=baseband.highTx=0;
        }
        if (delta>=512*1024) wanRadioSample(now);
        sample=marbleIpaTier(delta,now-sampleAt);
        sampleAt=now; lastBytes=bytes;
    }
    if (demand.update(now,bytes,ipaPeakMbps,sample)) marble_ipa_request_bw(demand.requested);
    if (!baseband.error) baseband.error=baseband_admit(1);
    if (!baseband.error) baseband.error=mwDrain(true);
    if (!baseband.error) {
        const uint64_t irq=__atomic_exchange_n(&mwIrqTime,0,__ATOMIC_ACQ_REL);
        const uint64_t start=mach_absolute_time();
        if (irq && start-irq>baseband.waitMax) baseband.waitMax=start-irq;
        baseband.error=mwDrain(false);
        const uint64_t elapsed=mach_absolute_time()-start;
        if (elapsed>baseband.drainMax) baseband.drainMax=elapsed;
    }
    if (!baseband.error && baseband.tx.produced!=baseband.tx.reclaimed &&
        (int32_t)(now-baseband.deadline)>=0) baseband.error=ETIMEDOUT;
    if (!baseband.error) {
        mwPostRx();
        mwIrqArm();
        // A completion may have arrived while IEOB was masked, after the
        // drain snapshot. Do not wait for a later IRQ or the 50 ms idle timer.
        const auto &rxRing=ipaRings[3];
        const auto &txRing=ipaRings[2];
        if (rd(ipaGsi,rxRing.ev_context+0x10)!=mwRing(rxRing.completion[2],baseband.rx.reclaimed) ||
            (baseband.tx.produced!=baseband.tx.reclaimed &&
             rd(ipaGsi,txRing.ev_context+0x10)!=mwRing(txRing.completion[2],baseband.tx.reclaimed)))
            wake(kEvRx);
    }
    if (now-baseband.lastCheck>=1000 || baseband.error) {
        baseband.lastCheck=now;
        v[9]=rd(ipaGsi,ipaRings[3].ch_context+0x10);
        v[10]=rd(ipaGsi,ipaRings[3].ch_context+0x18);
        v[11]=rd(ipaGsi,0x25200);v[12]=rd(ipaGsi,0x25240);
        if (!baseband.error && ((v[11]&1) || observeIpaAp())) baseband.error=EIO;
        v[27]=v[27]+1;
    }
    if (baseband.error) { marble_ipa_request_bw(0); mwIrqStop(); baseband.published=false; }
    v[2]=baseband.error;
    v[13]=uint32_t(baseband.rx.produced); v[14]=uint32_t(baseband.rx.reclaimed);
    v[15]=uint32_t(baseband.tx.produced); v[16]=uint32_t(baseband.tx.reclaimed);v[17]=baseband.rx_bad;
    v[28]=baseband.published;v[29]=baseband.rx_packets;
}

// XiguaModemBaseband.inc TX contract. The only sender is the MPSS
// thread. Encoding into the final bounce slots avoids a second copy.
extern "C" void xigua_baseband_tx_kick(void) { wake(kEvSend); }
extern "C" void marble_pdp_kick(void) { wake(kEvPdpTx); }
extern "C" bool marble_pdp_fast_tx(void);
extern "C" unsigned xigua_baseband_tx_capacity(void) {
    if (!baseband.published || baseband_admit(1)) return 0;
    const auto &tx=baseband.tx;
    if (tx.produced<tx.reclaimed || tx.produced-tx.reclaimed>=MwTxCount) return 0;
    const unsigned free=MwTxCount-unsigned(tx.produced-tx.reclaimed);
    return free<unsigned(XiguaBasebandTxBatch) ? free : unsigned(XiguaBasebandTxBatch);
}
extern "C" int xigua_baseband_tx_batch(uint32_t mux,const XiguaBasebandTxPacket *packets,unsigned count) {
    if (mux<1 || mux>4 || !packets || !count || count>XiguaBasebandTxBatch) return EINVAL;
    if (count>xigua_baseband_tx_capacity()) return EBUSY;
    auto &p=baseband.tx; const auto &r=ipaRings[2];
    unsigned transfers=0,aggregates=0;
    for (unsigned i=0;i<count;) {
        const uint64_t ord=p.produced+transfers;
        const unsigned off=mwOffset(true,ord);
        auto *frame=mwBuffer(off);
        unsigned bytes=0,first=i;
        while (i<count && (baseband.protocol!=9 || i-first<native_xigua_data[18])) {
            const auto &pkt=packets[i];
            if (!pkt.ip || !qm_ip_packet_family(pkt.ip,pkt.bytes)) return EINVAL;
            const unsigned configured=baseband.protocol==9 ? native_xigua_data[19] : unsigned(MwTxStride);
            const unsigned room=configured<unsigned(MwTxStride) ? configured : unsigned(MwTxStride);
            unsigned step=bytes<room ? marbleQmapAppend(frame+bytes,room-bytes,mux,pkt.ip,pkt.bytes,baseband.protocol==9) : 0;
            if (!step) break;
            bytes+=step;
            ++i;
        }
        if (!bytes) return EMSGSIZE;
        if (i-first>1) ++aggregates;
        auto *tre=mwBuffer(mwRing(r.transfer[2]-MwIova,ord));
        cim_tx_tre(tre,MwIova+off,bytes);
        cleanToPoc(frame,bytes);cleanToPoc(tre,16);
        ++transfers;
    }
    if (baseband_admit(1)) return ENETDOWN;
    if (p.produced==p.reclaimed) baseband.deadline=mft_ms()+3000;
    for (unsigned i=0;i<count;++i) baseband.txBytes+=packets[i].bytes;
    baseband.txPackets+=count;
    baseband.txAggregates+=aggregates;
    p.produced+=transfers;
    const unsigned pending=unsigned(p.produced-p.reclaimed);
    if (pending>baseband.highTx) baseband.highTx=pending;
    wr(ipaGsi,r.ch_db,mwRing(r.transfer[2],p.produced));
    return 0;
}
extern "C" int coachz_modem_data_send(uint32_t mux,const uint8_t *ip,uint32_t bytes) {
    const XiguaBasebandTxPacket packet={ip,bytes};
    return xigua_baseband_tx_batch(mux,&packet,1);
}
extern "C" void marble_nas_selection(unsigned sim, unsigned phase, unsigned error,
                                      unsigned usage, unsigned mode, unsigned bands) {
    IOLog("MarbleWAN selection sim=%u phase=%u error=%u usage=%d mode=%d sa1_8_78=%d\n",
          sim,phase,error,int(usage),int(mode),int(bands));
}
extern "C" void marble_wan_publication(unsigned active) {
    baseband.receiver=gDataReceiver;
    baseband.published=active==1 && baseband.receiver && !baseband_admit(1);
}
