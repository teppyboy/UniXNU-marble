// SPDX-License-Identifier: BSD-2-Clause-Patent
// MPSS-thread-only QRTR firmware service. The catalog is generated from the
// same stock NON-HLOS image as modem.mbn. Responses never open arbitrary paths.
#include "MarbleModemTftp.h"
constexpr unsigned kTftpPort=0x4300;
struct MarbleTransfer {
    uint32_t peer, last, first, total, span, offset, block, window, expires;
    uint8_t retries;
    const uint8_t *src;
    bool write, final;
};
struct MarbleTftp {
    MarbleTransfer transfer[MftSessions];
    uint8_t frame[MftMaxBlock+4], probe[512];
    unsigned probeBytes;
    bool probeValid;
    IOBufferMemoryDescriptor *owner;
    const uint8_t *pack;
    uint32_t fileCount, indexBytes, packBytes;
};
MarbleTftp *tftp;
static uint32_t mft_ms() {
    uint64_t ns=0; absolutetime_to_nanoseconds(mach_absolute_time(),&ns);
    return (uint32_t)(ns/1000000);
}
static int mft_load() {
    static const MftPackSpec specs[2]={
        // OS3.0.4.0.VMRCNXM
        {415,69736,47992244,{0x4f,0x05,0x3d,0x3f,0x25,0x31,0x79,0xdc,0xd2,0xad,0x30,0x3c,0x77,0x04,0xca,0x99,
                             0xe0,0xda,0xfb,0x6f,0xd5,0x1c,0xce,0x49,0x2b,0xc2,0x27,0x52,0xf4,0x91,0x78,0x6a}},
        // OS3.0.4.0.VMRMIXM
        {424,71248,48229978,{0x11,0x88,0x4a,0xbb,0x40,0x84,0xc6,0xee,0x21,0xbb,0x82,0xe3,0x08,0xfe,0x6d,0xe2,
                             0x09,0x9e,0xa0,0x66,0xfa,0x66,0x37,0x34,0xeb,0x08,0x83,0xff,0x75,0x3f,0x02,0xb2}},
    };
    auto *state=static_cast<MarbleTftp *>(IOMallocData(sizeof(MarbleTftp)));
    if (!state) return -ENOMEM;
    bzero(state,sizeof *state);
    int rc=-ENOENT;
    for (unsigned s=0;s<sizeof(specs)/sizeof(specs[0]);++s) {
        const auto &spec=specs[s];
        IOBufferMemoryDescriptor *buf=IOBufferMemoryDescriptor::withCapacity(spec.packBytes,kIODirectionInOut);
        uint8_t *p=buf?static_cast<uint8_t *>(buf->getBytesNoCopy()):nullptr;
        if (!p) { if (buf) buf->release(); rc=-ENOMEM; break; }
        if (!loadOptionalFile("/private/var/marble/modem/modem_pr.pack",p,spec.packBytes)) {
            buf->release(); continue;
        }
        if (mft_catalog(p,spec.packBytes,spec.files,spec.indexBytes)) {
            uint8_t digest[32]; SHA256_CTX ctx;
            SHA256_Init(&ctx); SHA256_Update(&ctx,p,spec.packBytes); SHA256_Final(digest,&ctx);
            if (!memcmp(digest,spec.sha256,sizeof digest)) {
                state->owner=buf; state->pack=p;
                state->fileCount=spec.files; state->indexBytes=spec.indexBytes; state->packBytes=spec.packBytes;
                rc=0; break;
            }
        }
        buf->release(); rc=-EINVAL; break;
    }
    if (rc) {
        IOFreeData(state,sizeof *state); return rc;
    }
    tftp=state;
    native_xigua_tftp[2]=(int32_t)state->fileCount; return 0;
}
static bool mft_emit(unsigned port,unsigned peer,const uint8_t *p,unsigned n) {
    if (n && !qrtrEmit(QCOM_QRTR_DATA,port,gRemoteNode,peer,p,n)) return true;
    native_xigua_tftp[11]=native_xigua_tftp[11]+1; return false;
}
static void mft_error(unsigned port,unsigned peer,unsigned error) {
    uint8_t err[]={0,5,0,(uint8_t)error,'U','n','a','v','a','i','l','a','b','l','e',0};
    native_xigua_tftp[10]=native_xigua_tftp[10]+1;
    native_xigua_tftp[12]=error;
    mft_emit(port,peer,err,sizeof err);
}
static void mft_window(MarbleTransfer &s,unsigned local,unsigned first) {
    auto *b=tftp->frame;
    s.first=first;
    s.expires=mft_ms()+2000;
    for (unsigned i=0;i<s.window;i++) {
        unsigned id=first+i,off=(id-1)*s.block;
        if (off>s.span || id>65535) { s={}; return; }
        const unsigned n=s.span-off<s.block?s.span-off:s.block;
        b[0]=0;b[1]=3;b[2]=(uint8_t)(id>>8);b[3]=(uint8_t)id;
        if (n) memcpy(b+4,s.src+s.offset+off,n);
        if (!mft_emit(local,s.peer,b,n+4)) { s={}; return; }
        native_xigua_tftp[7]=native_xigua_tftp[7]+1;
        native_xigua_tftp[8]=native_xigua_tftp[8]+n;
        s.last=id; s.final=n<s.block;
        if (s.final) break;
    }
}
static void mft_poll() {
    if (!tftp) return;
    const uint32_t now=mft_ms();
    for (unsigned i=0;i<MftSessions;i++) {
        auto &s=tftp->transfer[i];
        if (!s.peer || (int32_t)(now-s.expires)<0) continue;
        if (!s.write && s.first && s.retries<5) {
            ++s.retries;
            mft_window(s,kTftpPort+1+i,s.first);
            continue;
        }
        native_xigua_tftp[13]=native_xigua_tftp[13]+1;
        s={};
    }
}
static void mft_request(unsigned peer,const uint8_t *body,unsigned n) {
    auto *v=native_xigua_tftp;
    v[4]=v[4]+1;
    MftRequest r={};
    unsigned error=mft_parse(body,n,r);
    if (error) { mft_error(kTftpPort,peer,error);return; }
    unsigned slot=MftSessions;
    for (unsigned i=0;i<MftSessions;i++) {
        if (tftp->transfer[i].peer==peer) { slot=i; break; }
        if (slot==MftSessions && !tftp->transfer[i].peer) slot=i;
    }
    if (slot==MftSessions) { mft_error(kTftpPort,peer,0);return; }
    unsigned local=kTftpPort+1+slot;
    unsigned index=0;
    const uint8_t *src=nullptr;
    unsigned total=0, span=0;
    if (r.probe) {
        v[5]=v[5]+1;
        if (r.write) {
            for (auto &other:tftp->transfer)
                if (other.peer && other.src==tftp->probe) { mft_error(local,peer,2);return; }
            tftp->probeValid=false;tftp->probeBytes=0;
        } else if (!tftp->probeValid) { mft_error(local,peer,1);return; }
        src=tftp->probe;total=tftp->probeBytes;
    } else {
        src=mft_file(tftp->pack,r.name,total,index,tftp->fileCount,tftp->indexBytes,tftp->packBytes);
        if (!src) { mft_error(local,peer,1);return; }
        v[6]=v[6]+1; v[14]=index+1; v[15]=total;
        if (v[6]<=16) v[15+v[6]]=index+1;
    }
    error=mft_span(r,total,span);
    if (error) { mft_error(local,peer,error);return; }
    auto &s=tftp->transfer[slot]; s={};
    s.src=src;s.total=total;s.span=span;
    s.peer=peer;s.block=r.block;s.window=r.window;s.offset=r.seek;s.write=r.write;
    s.expires=mft_ms()+15000;
    if (r.present) {
        unsigned bytes=mft_oack(r,r.write?r.size:s.total,tftp->frame,sizeof tftp->frame);
        if (!mft_emit(local,peer,tftp->frame,bytes)) s={};
    } else if (r.write) {
        const uint8_t ack[]={0,4,0,0};
        if (!mft_emit(local,peer,ack,4)) s={};
    } else mft_window(s,local,1);
}
static void mft_input(unsigned local,unsigned node,unsigned peer,const uint8_t *p,unsigned n) {
    if (!tftp || node!=gRemoteNode || !peer || !p || n<2) return;
    if (local==kTftpPort) { mft_request(peer,p,n);return; }
    if (local<=kTftpPort || local>kTftpPort+MftSessions || n<4) return;
    auto &s=tftp->transfer[local-kTftpPort-1];
    if (s.peer!=peer) return;
    unsigned op=mft_be16(p),id=mft_be16(p+2);
    if (op==5) {
        native_xigua_tftp[12]=0x10000+id;
        s={};return;
    }
    s.expires=mft_ms()+15000;
    if (s.write) {
        // Sole writable name is the modem's volatile, bounded service probe.
        if (op!=3 || id!=s.last+1 || n-4>s.block || n-4>sizeof tftp->probe-tftp->probeBytes) {
            mft_error(local,peer,3);s={};return;
        }
        memcpy(tftp->probe+tftp->probeBytes,p+4,n-4); tftp->probeBytes+=n-4;
        s.last=id;
        const uint8_t ack[]={0,4,p[2],p[3]};
        if (!mft_emit(local,peer,ack,4)) { s={};return; }
        if (n-4<s.block) { tftp->probeValid=true;s={}; }
        return;
    }
    if (op!=4 || n!=4 || id!=s.last) return;
    s.retries=0;
    if (s.final) { native_xigua_tftp[9]=native_xigua_tftp[9]+1;s={};return; }
    mft_window(s,local,id+1);
}
