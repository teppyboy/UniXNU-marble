"""Check the IPA 5.1 admission gate shared by WDS and the modem worker."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


def require_qcom(test):
    from marble_xigua import qcom_source
    try:
        return qcom_source()
    except ValueError as error:
        if 'MARBLE_QCOM_BASEBAND' in os.environ:
            raise
        test.skipTest(str(error))


class MarbleWan(unittest.TestCase):
    def test_transport_ready(self):
        package = Path(__file__).resolve().parents[1] / 'package'
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / 'wan'
            subprocess.run(['clang++', '-std=c++17', '-Wall', '-Werror', '-I', package,
                            '-x', 'c++', '-', '-o', exe], check=True, text=True, input=r'''
#include <cassert>
#include "MarbleWanRegisters.h"
int main() {
    static_assert(mwProducer[9].offset==64 && mwProducer[9].value==0x22b);
    static_assert(mwConsumer[8].offset==104 && mwConsumer[8].value==1);
    uint32_t wan[30] = {1,5,0,19,0,0,0,2,2}, timers[12] = {};
    assert(mwTransportReady(wan, timers));
    timers[0] = 1;
    assert(!mwTransportReady(wan, timers));
    wan[3] = 23;
    assert(!mwTransportReady(wan, timers));
    timers[7] = timers[11] = 1;
    assert(mwTransportReady(wan, timers));
    wan[3] = 24;
    assert(!mwTransportReady(wan, timers));
    wan[3] = 23;
    wan[2] = 1;
    assert(!mwTransportReady(wan, timers));
    wan[2] = 0;
    wan[8] = 0;
    assert(!mwTransportReady(wan, timers));
}
''')
            subprocess.run([exe], check=True)

    def test_gsi_events_and_fallback(self):
        package = Path(__file__).resolve().parents[1] / 'package'
        source = (package / 'MarbleWan.inc').read_text()
        code = r'''
#include <cassert>
#include "MarbleGsi.h"
static unsigned native_xigua_wan_irq[4], regs[0x26000/4], wakes;
constexpr unsigned ipaGsi=1,kEvRx=8;
static uint64_t mach_absolute_time() { return 123; }
static bool masked;
static unsigned rd(unsigned,unsigned reg) {return regs[reg/4];}
static void wr(unsigned,unsigned reg,unsigned value) {
    regs[reg/4]=value;
    if (reg==MGIeobClear) regs[MGIeob/4]&=~value;
}
static void wake(unsigned event) {assert(event==kEvRx);++wakes;}
static int attach(unsigned id,bool edge,void (*)(void *),void *,void *,void *) {
    assert(id==464 && !edge); return 0;
}
static int mask(unsigned id,bool m) {assert(id==464); masked=m;return 0;}
static auto armcpu_spi_attach=attach;
static auto armcpu_spi_mask=mask;
#define IOLog(...) ((void)0)
struct { bool published; int error; struct {unsigned produced,reclaimed;} tx; } baseband;
'''
        code += source[source.index('static constexpr uint32_t kMwRings'):source.index('static void mwPoll()')]
        code += r'''
int main() {
    static_assert(MGReceiveFlags==0x20200 && MGModeration==0x140010);
    baseband.published=true;
    mwIrqAttach(); mwIrqArm();
    assert(mwInterrupts() && rd(0,MGIeobMask)==12 && rd(0,MGTypeMask)==8);
    wr(0,MGIeob,13); mwIsr(nullptr); assert(mwIrqTime==123);
    assert(wakes==1 && rd(0,MGIeob)==1 && !rd(0,MGIeobMask) && !rd(0,MGTypeMask));
    wr(0,MGIeob,8); mwIrqArm();
    assert(rd(0,MGIeob)==8 && rd(0,MGIeobMask)==12);
    mwIsr(nullptr);
    assert(native_xigua_wan_irq[0]==2 && !masked);
    for (int i=0;i<101;i++) {mwIrqArm(); mwIsr(nullptr);}
    assert(!mwInterrupts() && masked && mwWaitMs()==5);
    baseband.tx.produced++;
    assert(mwWaitMs()==1);
    mwIrqArm(); assert(!rd(0,MGTypeMask));
    mwIrqStop();
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / 'gsi'
            subprocess.run(['clang++', '-std=c++17', '-Wall', '-Werror', '-I', package,
                            '-x', 'c++', '-', '-o', exe], input=code, text=True, check=True)
            subprocess.run([exe], check=True)

    def test_waipio_votes(self):
        package = Path(__file__).resolve().parents[1] / 'package'
        code = r'''
#include <cassert>
#include "MarbleIpaBandwidth.h"
#include "MarbleIpaPeak.h"
#include "MarbleWanRegisters.h"
int main() {
    uint8_t msg[]={0x10,4,0,0x80,0x84,1,0,0x11,4,0,0,0x35,0x0c,0};
    MarbleIpaPeak peak={};
    assert(marbleIpaPeakRead(msg,sizeof msg,peak) && peak.up==99456 && peak.down==800000);
    assert(!marbleIpaPeakRead(msg,sizeof msg-1,peak));
    msg[7]=0x10; assert(!marbleIpaPeakRead(msg,sizeof msg,peak));
    assert(marbleIpaPeakRead(msg,7,peak) && peak.down==0);
    assert(marbleIpaClock(0,1000)==1 && marbleIpaClock(1,1000)==120);
    assert(marbleIpaClock(2,1000)==240 && marbleIpaClock(3,1000)==500);
    assert(marbleIpaClock(4,1000)==600 && marbleIpaClock(4,1)==0x3fff);
    assert(marbleIpaVote(7,1,0,1000,0)==((1u<<29)|120u));
    MarbleIpaDemand d={0,0,1,0};
    assert(d.update(0,0,0,0) && d.requested==1);
    assert(d.update(1,10,3074,0) && d.requested==2);
    assert(!d.update(2,10,0,0) && d.requested==2);
    assert(d.update(250,10,0,3) && d.requested==3);
    assert(!d.update(251,10,3074,0));
    assert(d.update(500,10,3074,1) && d.requested==2);
    assert(!d.update(2000,10,3074,0));
    assert(d.update(2001,10,3074,0) && !d.requested);
    assert(!d.update(2010,10,8000,0));
    assert(d.update(2011,11,3074,0) && d.requested==2);
    d.lastTraffic=UINT32_MAX-999;
    assert(!d.update(999,11,3074,0));
    assert(d.update(1000,11,3074,0) && !d.requested);
    assert(marbleIpaTier(62499999,250)==1);
    assert(marbleIpaTier(62500000,250)==2);
    assert(marbleIpaTier(125000000,250)==3);
    assert(marbleIpaTier(250000000,250)==4);
    assert(marbleIpaUnits(590000,16,64,1000)==0x3fff);
    assert(marbleIpaUnits(590000,16,64,1000000)==147);
    assert(marbleIpaUnits(0,16,64,1000000)==0);
    const unsigned valid=1u<<29;
    assert(marbleIpaVote(0,1,16,1000000,123)==(valid|(270u<<14)|123));
    assert(marbleIpaVote(1,1,4,1000000,500)==(valid|(647u<<14)|1900));
    assert(marbleIpaVote(1,0,4,1000000,500)==(valid|(500u<<14)|500));
    assert(marbleIpaVote(2,1,0,0,0)==(valid|8));
    assert(marbleIpaVote(3,0,16,1000000,0)==0);
    assert(marbleIpaVote(4,0,16,1000000,0)==(valid|(1u<<14)|1));
    assert(marbleIpaVote(5,1,0,0,0)==(valid|1));
    assert(marbleIpaVote(6,1,0,0,0)==(valid|1));
    static_assert(MwDlAggr==0xfe57d1);
    static_assert(mwIpaQos(0)==0x28 && mwIpaQos(0x01000070)==0x28);
    static_assert(mwIpaQos(0xffffffffu)==0xfeffffafu);
    static_assert(mwIpaQos(mwIpaQos(0x15306))==mwIpaQos(0x15306));
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / 'bcm'
            subprocess.run(['clang++', '-std=c++17', '-Wall', '-Werror', '-I', package,
                            '-x', 'c++', '-', '-o', exe], input=code, text=True, check=True)
            subprocess.run([exe], check=True)

    def test_qmap_packing(self):
        package = Path(__file__).resolve().parents[1] / 'package'
        code = r'''
#include <cassert>
#include <cstring>
#include <initializer_list>
#include "MarbleQmapBatch.h"
int main() {
    unsigned char out[4097], ip[1501]={0x45};
    for (unsigned n=20;n<=1500;++n) {
        memset(out,0xa5,sizeof out);
        unsigned len=marbleQmapAppend(out,4096,1,ip,n);
        assert(len%4==0 && len>=n+4 && len<n+8);
        assert(out[0]==len-4-n && out[1]==1 && ((out[2]<<8)|out[3])==int(len-4));
        assert(!memcmp(ip,out+4,n) && out[len]==0xa5);
        for (unsigned j=n+4;j<len;++j) assert(out[j]==0);
        assert(!marbleQmapAppend(out,len-1,1,ip,n));
        assert(!marbleQmapAppend(out,len+3,1,ip,n,true));
        assert(marbleQmapAppend(out,len+4,1,ip,n,true)==len+4);
        assert(out[0]==(0x40u|((len-4)-n)) && out[4]==4 && !out[5] && !out[6] && !out[7]);
        assert(((out[2]<<8)|out[3])==int(len-4) && !memcmp(ip,out+8,n));
        assert(out[len+4]==0xa5);
    }
    unsigned pos=0;
    for (unsigned n : {1400u,1399u,60u,61u}) {
        unsigned step=marbleQmapAppend(out+pos,4096-pos,2,ip,n);
        assert(step); pos+=step;
    }
    assert(pos==2940 && !marbleQmapAppend(out+pos,4096-pos,2,ip,1400));
    assert(!marbleQmapAppend(out,4096,5,ip,40));
    assert(!marbleQmapAppend(out,4096,1,ip,1501));
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / 'qmap'
            subprocess.run(['clang++', '-std=c++17', '-Wall', '-Werror', '-I', package,
                            '-x', 'c++', '-', '-o', exe], input=code, text=True, check=True)
            subprocess.run([exe], check=True)

    def test_wan_radio_observation(self):
        package = Path(__file__).resolve().parents[1] / 'package'
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / 'wan-radio'
            code = r'''
#include <cassert>
#include <cstring>
#include "MarbleRadioStatus.h"
struct RadioPeer { uint32_t node,port; uint16_t txn; bool waiting; };
static RadioPeer radioPeers[4]={};
enum { kRadioPort=0x4200, QCOM_QRTR_DATA=1 };
static unsigned sends,closes,reports;
static int qrtrEmit(unsigned,unsigned port,unsigned node,unsigned dst,const void *p,unsigned n) {
    const auto *a=static_cast<const uint8_t *>(p);
    assert(port==0x4207 && node==3 && dst==7 && n==7 && a[3]==0x31);
    ++sends; return 0;
}
static void basebandQrtrDelClient(unsigned p) { assert(p==0x4207); ++closes; }
static void IOLog(const char *,int count,int rat,unsigned band,unsigned ch,int bw) {
    assert(count==1 && rat==12 && band==301 && ch==633984 && bw==11); ++reports;
}
#include "MarbleWanRadio.inc"
int main() {
    radioPeers[2]={3,7,0,false};
    wanRadioSample(10); wanRadioSample(100); assert(sends==1);
    uint8_t r[]={2,1,0,0x31,0,27,0, 2,4,0,0,0,0,0,
                 0x11,8,0,1,12,45,1,0x80,0xac,9,0, 0x12,6,0,1,12,11,0,0,0};
    wanRadioReply(4,7,r,sizeof r); assert(!closes && !reports);
    wanRadioReply(3,7,r,sizeof r); assert(closes==1 && reports==1);
    wanRadioSample(10010); r[1]=2; r[17]=2;
    wanRadioReply(3,7,r,sizeof r); assert(closes==2 && reports==1);
}
'''
            subprocess.run(['clang++', '-std=c++17', '-Wall', '-Werror', '-I', package,
                            '-x', 'c++', '-', '-o', exe], input=code, text=True, check=True)
            subprocess.run([exe], check=True)

    def test_qmap_receive_formats(self):
        from marble_xigua import prepare_bridge
        qcom = require_qcom(self)
        with tempfile.TemporaryDirectory() as tmp:
            root = prepare_bridge(qcom, Path(tmp)).parent.parent
            (root/"xigua").symlink_to(root/"commcenter")
            package = Path(__file__).resolve().parents[1] / 'package'
            exe = Path(tmp) / 'qmap-rx'
            code = r'''
#include <cassert>
#include <cstring>
#include "MarbleWan.h"
int main() {
    uint8_t b[256]={}, ipv4[21]={0x45,0,0,21}, ipv6[40]={0x60};
    unsigned a=marbleQmapAppend(b,sizeof b,1,ipv4,sizeof ipv4,true);
    unsigned n=a+marbleQmapAppend(b+a,sizeof b-a,2,ipv6,sizeof ipv6,false);
    assert(a==32 && n==76);
    QmQmapFrame f={}; size_t pos=0;
    uint8_t tcp[40]={0x45}; tcp[9]=6; tcp[32]=0x50;
    assert(mwVerifiedTransport(tcp,40,4)); tcp[6]=0x20; assert(!mwVerifiedTransport(tcp,40,4));
    uint8_t udp[48]={0x60}; udp[6]=17; udp[45]=8; udp[47]=1;
    assert(mwVerifiedTransport(udp,48,6)); udp[47]=0; assert(!mwVerifiedTransport(udp,48,6));
    udp[6]=44; assert(!mwVerifiedTransport(udp,48,6));
    for (unsigned i=1;i<a;++i) {
        assert(qm_qmap_next(b,i,&pos,&f)<0 && !pos);
    }
    b[4]=2; assert(qm_qmap_next(b,n,&pos,&f)<0 && !pos);
    b[4]=5; assert(qm_qmap_next(b,n,&pos,&f)<0 && !pos);
    b[4]=4; b[5]=0x80;
    assert(!qm_qmap_next(b,n,&pos,&f) && pos==a && f.data==b+8 && f.bytes==21 && f.family==4);
    assert(!qm_qmap_next(b,n,&pos,&f) && pos==n && f.data==b+a+4 && f.mux==2 && f.family==6);
    assert(qm_qmap_next(b,n,&pos,&f)==QmQmapDone);
    unsigned d[30]={};
    d[10]=1; d[12]=0x1ef; d[4]=d[13]=2; d[5]=d[6]=d[14]=d[15]=9;
    d[7]=d[16]=d[18]=8; d[8]=d[17]=63; d[19]=4096;
    assert(mwReady(d)); d[14]=5; assert(!mwReady(d));
    d[14]=9; d[17]=64; assert(!mwReady(d));
}
'''
            subprocess.run(['clang++', '-std=c++17', '-Wall', '-Werror', '-I', package,
                            '-I', root, '-I', qcom/'ipa', '-I', qcom/'include',
                            '-x', 'c++', '-', '-o', exe], input=code, text=True, check=True)
            subprocess.run([exe], check=True)

    def test_staged_wda_profiles(self):
        from marble_xigua import prepare_bridge
        with tempfile.TemporaryDirectory() as tmp:
            src = prepare_bridge(require_qcom(self), Path(tmp)).parent
            exe = Path(tmp) / 'wda'
            code = r'''
#include <cassert>
#include <cstddef>
#include "MarbleDataPort.h"
int main() {
    cbd_setup s={};
    s.step=CBD_DPM; s.has_wda=s.has_dpm=1;
    uint8_t out[128]; uint32_t svc;
    auto n=cbd_next(&s,out,sizeof out,&svc);
    assert(n && svc==CBD_SVC_WDA && s.step==CBD_WDA);
    assert(cbd_u32(out,n,0x12)==9 && cbd_u32(out,n,0x13)==9);
    assert(cbd_u32(out,n,0x15)==63 && cbd_u32(out,n,0x16)==64844);
    assert(cbd_u32(out,n,0x1b)==32 && cbd_u32(out,n,0x1c)==16384);
    const auto txn=s.txn;
    s.step=CBD_DPM; s.single_only=1;
    n=cbd_next(&s,out,sizeof out,&svc);
    assert(n && s.txn!=txn && svc==CBD_SVC_WDA);
    assert(cbd_u32(out,n,0x12)==5 && cbd_u32(out,n,0x13)==5);
    assert(cbd_u32(out,n,0x15)==1 && cbd_u32(out,n,0x16)==2048);
    assert(cbd_u32(out,n,0x1b)==1 && cbd_u32(out,n,0x1c)==2048);
    QmDataFormat v={};
    v.present=0x1ef; v.link=2; v.ul=v.dl=5; v.dl_count=v.ul_count=1;
    v.dl_bytes=63; v.ul_bytes=2048;
    assert(marble_wda_rx_limits(&v));
    v.dl_count=8; assert(!marble_wda_rx_limits(&v));
    v.ul=v.dl=9; assert(marble_wda_rx_limits(&v));
    v.dl_bytes=64; assert(!marble_wda_rx_limits(&v));
    v.ul=5; assert(!qm_wda_qmap_protocol_verified(&v)); v.ul=9;
    v.dl_count=63; v.dl_bytes=64844; v.ul_count=32; v.ul_bytes=16384;
    assert(marble_wda_rx_limits(&v));
    ++v.ul_bytes; assert(!marble_wda_rx_limits(&v));
    --v.ul_bytes; ++v.dl_count; assert(!marble_wda_rx_limits(&v));
}
'''
            subprocess.run(['clang++', '-std=c++17', '-Wall', '-Werror', '-I', src,
                            '-x', 'c++', '-', '-o', exe], input=code, text=True, check=True)
            subprocess.run([exe], check=True)

    def test_burst_budget_and_continuation(self):
        from marble_xigua import prepare_bridge
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = prepare_bridge(require_qcom(self), root).parent
            source = (src / 'MarblePdp.cpp').read_text()
            local_header = Path(__file__).resolve().parents[1]/'package/XiguaBasebandTx.h'
            self.assertIn('XiguaBasebandTxBatch=32', local_header.read_text())
            self.assertIn('XiguaBasebandTxBatch=32', (src/'XiguaBasebandTx.h').read_text())
            code = r'''
#include <cassert>
#include <cstdint>
struct bb_pdp_if { void *ifp; };
static unsigned slots, backlog, kicks, calls;
static unsigned xigua_baseband_tx_capacity() { return slots>32?32:slots; }
static void marble_pdp_kick() { ++kicks; }
static int ifnet_get_sndq_len(void *, uint32_t *p) { *p=backlog; return 0; }
static unsigned bb_pdp_drain(bb_pdp_if *, unsigned mux,unsigned capacity) {
    assert(mux==1 && capacity && capacity<=32 && capacity<=slots);
    unsigned sent=backlog<capacity ? backlog : capacity;
    backlog-=sent;
    if (sent) --slots;
    ++calls;
    return sent;
}
'''
            code += source[source.index('static void marble_pdp_burst('):
                           source.index('extern "C" bool marble_pdp_fast_tx(')]
            code += r'''
int main() {
    bb_pdp_if p={};
    backlog=130; slots=32;
    marble_pdp_burst(&p,1);
    assert(calls==4 && kicks==1 && backlog==8);
    marble_pdp_burst(&p,1);
    assert(backlog==0 && kicks==1);
    slots=1; backlog=18;
    marble_pdp_burst(&p,1);
    assert(backlog==17 && !slots && kicks==1);
    slots=8;
    marble_pdp_burst(&p,1);
    assert(!backlog && kicks==1);
}
'''
            exe = root / 'burst'
            subprocess.run(['clang++', '-std=c++17', '-Wall', '-Werror',
                            '-x', 'c++', '-', '-o', exe], input=code, text=True, check=True)
            subprocess.run([exe], check=True)

    def test_receive_list_ownership(self):
        from marble_xigua import prepare_bridge
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = prepare_bridge(require_qcom(self), root).parent
            source = (src / 'MarblePdp.cpp').read_text()
            code = r'''
#include <cassert>
#include <cstdint>
struct packet { packet *next; };
using mbuf_t=packet *;
using errno_t=int;
struct bb_pdp_if { void *ifp; unsigned dropped,rx,bytes_in; };
struct ifnet_stat_increment_param { unsigned packets_in,bytes_in; };
static unsigned live,lists,singles;
static bool failList,failSingle;
static int bb_pdp_lock;
static void IOLockLock(int) {}
static void IOLockUnlock(int) {}
enum { MBUF_DONTWAIT=1 };
static packet *mbuf_nextpkt(packet *p) { return p->next; }
static void mbuf_setnextpkt(packet *p,packet *next) { p->next=next; }
static int mbuf_allocpacket_list(unsigned n,int,unsigned size,unsigned *chunks,packet **head) {
    assert(!*head && *chunks==1 && size==2048 && n && n<=16);
    ++lists;
    if (failList) return 1;
    while (n--) { *head=new packet{*head}; ++live; }
    return 0;
}
static int mbuf_allocpacket(int,unsigned,void *,packet **p) {
    ++singles;
    if (failSingle) return 1;
    *p=new packet{}; ++live; return 0;
}
static unsigned mbuf_freem_list(packet *p) {
    unsigned freed=0;
    while (p) { auto next=p->next; delete p; p=next; --live; ++freed; }
    return freed;
}
static int ifnet_input(void *,packet *p,ifnet_stat_increment_param *inc) {
    assert(mbuf_freem_list(p)==inc->packets_in);
    return 0;
}
'''
            code += source[source.index('// Only the MPSS worker calls receive'):
                           source.index('static void bb_pdp_receive(')]
            code += r'''
int main() {
    bb_pdp_if iface={};
    for (unsigned n=1;n<=32;++n) {
        singles=lists=0;
        for (unsigned i=0;i<n;++i) {
            auto m=marble_rx_allocate(1400);
            assert(m && !m->next);
            m->next=marble_rx.head; marble_rx.head=m;
            marble_rx.owner=&iface; ++marble_rx.count;
        }
        assert(singles==(n<4?n:4));
        if (n==32) assert(lists==3);
        marble_pdp_flush_rx();
        assert(!live && !marble_rx.spare && !marble_rx.count);
    }
    marble_rx.count=4; failList=true;
    auto one=marble_rx_allocate(1400);
    assert(one && !one->next); mbuf_freem_list(one);
    failSingle=true;
    assert(!marble_rx_allocate(1400) && !live);
}
'''
            exe = root / 'rx-list'
            subprocess.run(['clang++', '-std=c++17', '-Wall', '-Werror',
                            '-x', 'c++', '-', '-o', exe], input=code, text=True, check=True)
            subprocess.run([exe], check=True)

    def test_activation_rejection_requires_disconnected_status(self):
        from marble_xigua import prepare_bridge
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = prepare_bridge(require_qcom(self), root).parent
            text = (src/'MarbleEmbedded.inc').read_text()
            code = r'''
#include <cassert>
#include <cstring>
#include "ims/QcomModemWdsSession.h"
constexpr unsigned kWdsSetupLeadMs=80000;
static bool bb_cellular_has_time(unsigned,unsigned) {return true;}
'''
            code += text[text.index('constexpr uint32_t kRatRetryDelayMs'):text.index('EmbeddedBearer bb_embedded;')]
            code += text[text.index('static bool marble_verify_rejection'):text.index('bool bb_embedded_reply(')]
            code += r'''
int main() {
    for (unsigned state=1;state<=4;++state) {
        EmbeddedBearer b={}; b.epoch=1; b.admitted=true;
        auto &s=b.session; s.epoch=1; s.pending=true; s.require_connected=true;
        s.phase=QmWdsSessionStart; s.message=QmWdsStart; s.transaction=9; s.deadline=5000;
        uint8_t fail[]={2,9,0,0x20,0,26,0,2,4,0,1,0,14,0,0x10,2,0,0xf8,3,
                        0x11,4,0,6,0,31,0,1,4,0,0,0,0,0};
        int rc=qm_wds_session_receive(&s,1,1,0,0,0,fail,sizeof fail,100);
        assert(rc==QmMalformed && s.uncertain && s.last_reply.call_end==1016);
        auto other=b; other.session.last_reply.verbose_reason=29;
        assert(!marble_verify_rejection(other,rc,101));
        other=b; other.start_retries=2; assert(!marble_verify_rejection(other,rc,101));
        other=b; other.session.handle=1; assert(!marble_verify_rejection(other,rc,101));
        assert(!marble_verify_rejection(b,ETIMEDOUT,101));
        assert(marble_verify_rejection(b,rc,101) && s.uncertain && !b.retry_after);
        uint8_t req[160]={};
        assert(qm_wds_session_next(&s,1,1,102,req,sizeof req)==7 && req[3]==0x22);
        qm_wds_session_sent(&s,1,1,0,102);
        uint8_t status[]={2,10,0,0x22,0,11,0,2,4,0,0,0,0,0,1,1,0,uint8_t(state)};
        assert(qm_wds_session_receive(&s,1,1,0,0,0,fail,sizeof fail,103)==QmUnrelated);
        rc=qm_wds_session_receive(&s,1,1,0,0,0,status,sizeof status,104);
        assert(marble_verify_rejection(b,rc,104)==(state==1));
        assert(b.retry_after==(state==1?3104u:0u) && s.uncertain==(state!=1));
    }
}
'''
            exe = root/'reject'
            subprocess.run(['clang++', '-std=c++17', '-I', src.parent, '-I', src,
                            '-x', 'c++', '-', '-o', exe], input=code, text=True, check=True)
            subprocess.run([exe], check=True)

    def test_wds_live_monitor(self):
        from marble_xigua import prepare_bridge
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = prepare_bridge(require_qcom(self), root).parent
            text = (src/'MarbleWdsOwner.inc').read_text()
            code = r'''
#include <cassert>
#include <cstring>
#include "ims/QcomModemWdsSession.h"
static unsigned now, native_xigua_wds[32];
static bool canSend=true;
static unsigned bb_now_ms() {return now;}
static bool bb_queue_tx(unsigned,unsigned,unsigned,const uint8_t *,unsigned) {return canSend;}
static bool marbleStatsReply(const uint8_t *,unsigned) {return false;}
static void marbleStatsPoll(QmWdsSession &,unsigned) {}
'''
            i = text.index('static uint16_t mwdsMonitorTxn')
            code += text[i:text.index('extern "C"',i)]
            code += r'''
int main() {
    QmWdsSession s={}; s.ready=true; s.handle=42; s.started=true;
    bool closing=false;
    marbleMonitor(s,0);
    assert(mwdsMonitorDeadline==5000);
    marbleMonitor(s,5000);
    assert(!s.failed && s.ready && !mwdsMonitorDeadline && mwdsMonitorNext==6000);
    canSend=false; marbleMonitor(s,6000);
    assert(!s.failed && !mwdsMonitorDeadline && mwdsMonitorNext==8000);
    canSend=true; marbleMonitor(s,8000);
    now=8001;
    uint8_t reply[]={2,1,0x81,0x22,0,11,0,2,4,0,0,0,0,0,1,1,0,1};
    assert(marbleMonitorReply(s,reply,sizeof reply,closing) && !closing && mwdsMonitorDeadline);
    for (unsigned state: {3u,4u,2u,1u}) {
        cbd_wr16(reply+1,mwdsMonitorTxn);
        reply[17]=state;
        assert(marbleMonitorReply(s,reply,sizeof reply,closing));
        assert(!s.failed && s.ready && s.handle==42 && closing==(state==1));
        if (!closing) { now=mwdsMonitorNext; marbleMonitor(s,now); }
    }
    assert(native_xigua_wds[24]==1 && s.connection==1);
    mwdsMonitorTxn=UINT16_MAX;
    marbleMonitor(s,mwdsMonitorNext);
    assert(mwdsMonitorTxn==0x8101);
}
'''
            exe = root/'monitor'
            subprocess.run(['clang++', '-std=c++17', '-include', 'initializer_list',
                            '-I', src.parent, '-I', src, '-x', 'c++', '-', '-o', exe],
                           input=code, text=True, check=True)
            subprocess.run([exe], check=True)

    def test_handover_keeps_verified_bearer(self):
        from marble_xigua import prepare_bridge
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = prepare_bridge(require_qcom(self), root).parent
            text = (src/'MarbleWdsOwner.inc').read_text()
            code = r'''
#include <cassert>
#include <cstring>
#include "ims/QcomModemWdsSession.h"
static int native_xigua_control[20],native_xigua_dds[24],native_radio_status[4][8];
static int native_xigua_nas2[16],native_xigua_uim[11],native_xigua_nas[16];
static uint64_t mwdsCookie=257;
static uint64_t mdCookie(unsigned sub) {return 257*sub;}
'''
            code += text[text.index('static bool marbleBearerOwner'):text.index('static bool marbleCanStart')]
            code += r'''
int main() {
    QmWdsSession s={};
    s.config.subscription=s.bound=1; s.ready=true; s.handle=5; s.connection=2;
    native_xigua_control[10]=native_xigua_dds[0]=native_xigua_nas[3]=1;
    native_xigua_uim[3]=native_xigua_uim[5]=1;
    native_xigua_uim[6]=2;native_xigua_uim[7]=7;
    auto *d=native_radio_status[0], *r=native_radio_status[2];
    d[1]=r[1]=r[3]=r[5]=1;
    assert(marbleKeepBearer(s));
    r[2]=-3;r[3]=-1;assert(marbleKeepBearer(s));
    r[2]=0;r[3]=0;assert(marbleKeepBearer(s));
    r[3]=2;r[5]=2;assert(marbleKeepBearer(s));
    s.connection=1;assert(marbleBearerOwner(s) && !marbleKeepBearer(s));
    s.connection=2;r[5]=1;
    r[3]=1;d[3]=1;assert(!marbleKeepBearer(s));
    d[3]=0;mwdsCookie=514;assert(!marbleKeepBearer(s));
    s.config.subscription=s.bound=2;native_xigua_nas2[3]=1;
    assert(marbleKeepBearer(s));
    s.uncertain=true;assert(!marbleKeepBearer(s));
    s.uncertain=false; s.handle=0;assert(!marbleKeepBearer(s));
}
'''
            exe=root/'handover'
            subprocess.run(['clang++','-std=c++17','-I',src.parent,'-I',src,
                            '-x','c++','-','-o',exe],input=code,text=True,check=True)
            subprocess.run([exe],check=True)
