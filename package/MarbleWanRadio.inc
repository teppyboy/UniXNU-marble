// SPDX-License-Identifier: BSD-2-Clause-Patent
// QMI NAS Get RF Band Information (0x31). Sample only during bulk traffic.
// Use a separate port so neither CommCenter nor the SIM poll loses a reply.
static RadioPeer wanRadio;
static constexpr unsigned kWanRadioPort=kRadioPort+7;
static void wanRadioSample(uint32_t now) {
    static uint32_t sent;
    const auto &nas=radioPeers[2];
    if (!nas.port || (sent && now-sent<10000)) return;
    if (wanRadio.waiting) basebandQrtrDelClient(kWanRadioPort);
    sent=now;
    if (!++wanRadio.txn) ++wanRadio.txn;
    wanRadio.node=nas.node;
    wanRadio.port=nas.port;
    uint8_t req[]={0,uint8_t(wanRadio.txn),uint8_t(wanRadio.txn>>8),0x31,0,0,0};
    wanRadio.waiting=!qrtrEmit(QCOM_QRTR_DATA,kWanRadioPort,nas.node,nas.port,req,sizeof req);
}
static void wanRadioReply(unsigned node,unsigned port,const uint8_t *p,unsigned n) {
    if (!wanRadio.waiting || node!=wanRadio.node || port!=wanRadio.port || n<7 ||
        p[0]!=2 || marble_radio_u16(p+1)!=wanRadio.txn || marble_radio_u16(p+3)!=0x31) return;
    wanRadio.waiting=false;
    basebandQrtrDelClient(kWanRadioPort);
    if (marble_radio_u16(p+5)!=n-7) return;
    const uint8_t *rf=nullptr,*bw=nullptr;
    bool ok=false;
    for (unsigned i=7;i<n;) {
        if (n-i<3) return;
        const unsigned type=p[i],len=marble_radio_u16(p+i+1);
        i+=3;
        if (len>n-i) return;
        auto *v=p+i;
        if (type==2 && len==4) ok=!marble_radio_u16(v) && !marble_radio_u16(v+2);
        if (type==0x11 && len && len==1u+7u*v[0]) rf=v;
        if (type==0x12 && len && len==1u+5u*v[0]) bw=v;
        i+=len;
    }
    if (!ok || !rf) return;
    for (unsigned i=0;i<rf[0] && i<4;++i) {
        auto *f=rf+1+7*i;
        unsigned width=~0u;
        if (bw && i<bw[0] && bw[1+5*i]==f[0]) memcpy(&width,bw+2+5*i,4);
        uint32_t channel;
        memcpy(&channel,f+3,4);
        IOLog("MarbleWAN RF entries=%u rat=%u band=%u channel=%u bwCode=%d\n",
              rf[0],f[0],marble_radio_u16(f+1),channel,int(width));
    }
}
