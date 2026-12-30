#!/usr/bin/env python3
"""Feed framed QRTR and SSC fixtures through the real board callbacks on the host."""
import os
import struct
import subprocess
import tempfile
from pathlib import Path

PKG = Path(__file__).resolve().parents[2] / 'package'


def field(key, data):
    assert len(data) < 128
    return bytes([key, len(data)]) + data


def suid(low, high):
    return struct.pack('<BQBQ', 9, low, 17, high)


def event(msg, payload, ticks=0x123456789):
    return field(18, struct.pack('<BIBQ', 13, msg, 17, ticks) + field(26, payload))


def qmi(kind, msg, tlv):
    return struct.pack('<BHHH', kind, 7, msg, len(tlv)) + tlv


def report(pb):
    return qmi(4, 0x21, struct.pack('<BHQBHH', 1, 8, 12, 2, len(pb) + 2, len(pb)) + pb)


def wire(kind, data, port=2, src=77):
    return struct.pack('<8I', 1, kind, 5, src, 0, len(data), 1, port) + data


def control(kind, service=0):
    return wire(kind, struct.pack('<5I', kind, service, 1, 5, 77), 0xfffffffe, 0xfffffffe)


uid = suid(0x1234567800000001, 0x100000002)
lookup = field(10, suid(0xabababababababab, 0xabababababababab))
result = event(768, field(10, b'accel') + field(18, uid))
empty = event(768, field(10, b'gyro'))
frames = {
    'hello': control(2), 'available': control(4, 400), 'gone': control(5, 400),
    'confirmed': struct.pack('<8I',1,1,5,77,1,14,1,2)+qmi(2,32,bytes.fromhex('02040000000000')),
    'response': wire(1, qmi(2, 32, bytes.fromhex('02040000000000'))),
    'lookup': wire(1, report(result + empty + lookup)),
    'foreign': wire(1, report(result + lookup), src=76),
    'broken': wire(1, report(result + lookup + field(18, b'\x0d\x00'))),
    'bad_attr': wire(1, report(field(10, uid) + event(128, b'\x0a\x00'))),
}
def attribute(key, value):
    return field(10, bytes([8, key]) + field(18, field(10, value)))

attrs = attribute(6, struct.pack('<Bf', 29, 12.5)) + attribute(16, struct.pack('<BQ', 33, 0))
frames['attr'] = wire(1, report(field(10, uid) + event(128, attrs)).replace(bytes([4,7,0,33]), bytes([4,7,0,34]), 1))
for name, sensor in [('registry', b''), ('resampler', field(18, suid(55,66))), ('timer', field(18, suid(77,88)))]:
    frames[name+'_probe'] = wire(1, report(lookup + event(768, field(10, name.encode()) + sensor)))
def sample(name, sensor, message, data, ticks=0x123456789):
    frames[name] = wire(1, report(field(10, sensor) + event(message, data, ticks)))

gyro, als, prox = suid(3, 4), suid(5, 6), suid(7, 8)
for name, sensor in [('gyro', gyro), ('ambient_light', als), ('proximity', prox)]:
    frames[name + '_found'] = wire(1, report(lookup + event(768, field(10, name.encode()) + field(18, sensor))))
vector = field(10, struct.pack('<3f', 1.25, -2.5, 0)) + bytes([16, 3])
sample('accel_event', uid, 1025, vector)
sample('gyro_event', gyro, 1025, b''.join(struct.pack('<Bf', 13, f) for f in (0.125, 0.5, -1.25)))
sample('light_event', als, 1025, field(10, struct.pack('<f', 42.5)))
sample('near_event', prox, 769, bytes([8, 1, 16, 12, 24, 3]))
sample('far_event', prox, 1031, bytes([8, 0, 16, 55, 24, 3]), 0x223456789)
sample('bad_near', prox, 769, bytes([8, 2]))
sample('bad_class', uid, 769, bytes([8, 1]))
sample('no_time', uid, 1025, vector, 0)
sample('short_vector', uid, 1025, field(10, struct.pack('<f', 2)))
sample('bad_number', uid, 1025, field(10, struct.pack('<3f', 1, float('nan'), 3)))
sample('empty_event', uid, 1025, bytes([16, 3]))
sample('error_event', uid, 130, bytes([8, 1]))
aux = suid(91, 95)
aux_name = field(10, b'ambient_light_cal_strm')
frames['aux_found'] = wire(1, report(lookup + event(768, aux_name + field(18, aux))))
frames['aux_removed'] = wire(1, report(lookup + event(768, aux_name)))
for name, rate in [('aux_attr', 5.0), ('aux_wrong_rate', 10.0)]:
    sample(name, aux, 128, attribute(6, struct.pack('<Bf', 29, rate)) +
           attribute(16, struct.pack('<BQ', 33, 0)))
def light_fixture(name, signal, ticks, gain=256, count=16, accuracy: int | None = 3):
    values = [0, signal, gain, 20, 1370, 580, 600, 315] + [0] * 8
    data = field(10, struct.pack(f'<{count}f', *values[:count]))
    sample(name, aux, 1025, data + (bytes([16, accuracy]) if accuracy is not None else b''), ticks)
light_fixture('aux_high', 628.45, 100)
light_fixture('aux_repeat', 84.42, 100)
light_fixture('aux_old', 84.42, 99)
light_fixture('aux_nan', float('nan'), 101)
light_fixture('aux_gain', 120, 102, gain=0)
light_fixture('aux_short', 120, 103, count=8)
light_fixture('aux_unknown', 120, 104, accuracy=None)
light_fixture('aux_unreliable', 120, 105, accuracy=0)
light_fixture('aux_negative', -1, 106)
light_fixture('aux_low', 84.42, 107)
pd_path=b'msm/slpi/sensor_pd'
def pd_frame(kind,msg,tlvs,src=78,tx=1):
    return wire(1,struct.pack('<BHHH',kind,tx,msg,len(tlvs))+tlvs,port=3,src=src)
def notifier(instance):
    return wire(4,struct.pack('<5I',4,66,instance,5,78),0xfffffffe,0xfffffffe)
pd_ok=bytes.fromhex('02040000000000100400ffffff1f')
pd_ind=bytes.fromhex('010400ffffff1f02')+bytes([len(pd_path),0])+pd_path+bytes.fromhex('0302003412')
frames.update(pd_other=notifier(0x4a01),pd_service=notifier(0x5a01),
              pd_wrong=pd_frame(2,32,pd_ok,src=79),pd_late=pd_frame(2,32,pd_ok,tx=2),
              pd_down=pd_frame(2,32,pd_ok[:-1]+bytes([15])),
              pd_up=pd_frame(4,34,pd_ind),pd_stale=pd_frame(2,32,pd_ok),
              pd_fake=pd_frame(4,34,pd_ind.replace(b'slpi',b'adsp')),
              pd_gone=wire(5,struct.pack('<5I',5,66,0x5a01,5,78),0xfffffffe,0xfffffffe))
source = r'''
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "MarbleAdsp.h"
#include "MarbleSsc.h"
#include "QcomQrtr.h"
extern void marble_qrtr_start(void);
extern int marble_ssc_snapshot(uint32_t *);
extern int marble_ssc_diagnostics(uint32_t *);
extern void marble_ssc_enable_capture(void);
extern void marble_ssc_display_power(int on);
static unsigned wake_count;
void marble_motion_notify(void) {}
void marble_adsp_wake_ssc(void) { ++wake_count; }
extern void marble_ssc_probe(uint32_t *,uint32_t *,uint32_t *);
extern void marble_qrtr_slpi_start(void);
static void *link_ctx;
static unsigned continuous, onchange, resumes, registered, ack;
extern uint32_t marble_slpi_pd_status(void);
static MarbleAdspClient audio;
static MarbleAdspClient channel;
static unsigned sent, announcements, queries, pickup_queries;
static char dummy;
MarbleAdspChannel *marble_adsp_channel(const char *name,uint32_t size,uint32_t count,int active,
                                        const MarbleAdspClient *cb,void *ctx) {
    assert(!strcmp(name,"IPCRTR") && !active && !ctx && size >= 1024 && count >= 4);
    audio = *cb;
    return (MarbleAdspChannel *)&dummy;
}
MarbleAdspChannel *marble_slpi_channel(const char *name,uint32_t size,uint32_t count,int active,
                                        const MarbleAdspClient *cb,void *ctx) {
    assert(!strcmp(name,"IPCRTR") && !active && ctx && size >= 0x4400 && count >= 4);
    link_ctx = ctx; channel = *cb;
    return (MarbleAdspChannel *)&dummy;
}
int marble_adsp_send(MarbleAdspChannel *c,const void *bytes,uint32_t len) {
    (void)c; (void)bytes; (void)len; return 0;
}
static unsigned gyro_test, gyro_attrs, gyro_enables;
static unsigned reconcile, refuse_disable, accel_fast, accel_slow, gyro_off, light_on;
static unsigned now_ms, room_at_ms, accel_attempts, accel_attrs;
int marble_slpi_send(MarbleAdspChannel *c,const void *bytes,uint32_t len) {
    const uint8_t *p = bytes;
    assert(c && len >= 32 && len <= 512);
    if (p[4] == QCOM_QRTR_NEW_SERVER) { assert(p[36] == 0x40); ++announcements; }
    if (p[4] == QCOM_QRTR_RESUME_TX) {
        uint32_t h[13];
        assert(len == sizeof h);
        memcpy(h,p,sizeof h);
        assert(h[2] == 1 && h[3] == 2 && h[4] == 0 && h[5] == 20 && h[6] == 5 && h[7] == 77);
        assert(h[8] == 7 && h[9] == 1 && h[10] == 2 && !h[11] && !h[12]);
        ++resumes;
    }
    if (p[4] == QCOM_QRTR_DATA && p[12]==3) {
        QcomQmiMessage m; uint32_t n=0;
        assert(p[28]==78 && !qcom_qmi_parse(p+32,len-32,&m) && m.type==0);
        const uint8_t *v=qcom_qmi_tlv(&m,m.message==32?2:1,&n);
        assert(v && n==18 && !memcmp(v,"msm/slpi/sensor_pd",18));
        if (m.message==32) {
            v=qcom_qmi_tlv(&m,1,&n); assert(v && n==1 && *v==1 && m.transaction==1); ++registered;
        } else {
            v=qcom_qmi_tlv(&m,2,&n); assert(m.message==35 && v && n==2 && v[0]==0x34 && v[1]==0x12); ++ack;
        }
        return 0;
    }
    if (p[4] == QCOM_QRTR_DATA) {
        static const char *names[] = {"accel", "gyro", "ambient_light", "proximity"};
        assert(p[12] == 2 && p[28] == 77 && p[32] == 0 && p[35] == 0x20);
        if (queries < 4) {
            unsigned found = 0;
            size_t n = strlen(names[queries]);
            for (unsigned i = 32; i+n <= len; ++i)
                if (p[i-1] == n && !memcmp(p+i,names[queries],n)) found++;
            assert(found == 1);
        }
        MarbleSscQmi m;
        uint32_t qmi_len;
        memcpy(&qmi_len, p+20, 4);
        assert(qmi_len <= len-32 && len-32-qmi_len < 4);
        assert(!marble_ssc_parse_qmi(p+32, qmi_len, &m));
        uint16_t size;
        const uint8_t *large = marble_ssc_qmi_tlv(&m, 16, &size);
        assert(large && size == 1 && *large == 1);
        const uint8_t *pb = marble_ssc_qmi_tlv(&m, 1, &size);
        assert(pb && size >= 35 && pb[22] == 0x15);
        uint32_t id;
        memcpy(&id, pb+23, 4);
        if (reconcile) {
            if (id == MARBLE_SSC_MSG_ATTR_REQ && pb[5] == 1) ++accel_attrs;
            if (id == MARBLE_SSC_MSG_DISABLE && pb[5] == 3) {
                if (refuse_disable) { refuse_disable = 0; return -1; }
                ++gyro_off;
            } else if (id == MARBLE_SSC_MSG_ENABLE_CONT && pb[5] == 3) {
                ++gyro_enables;
            } else if (id == MARBLE_SSC_MSG_ENABLE_CONT && pb[5] == 1) {
                static const uint8_t fast[] = {0xa0,0x8d,6}, slow[] = {0x90,0xa1,15};
                assert(size == 52 && !memcmp(pb+38, pb+42, 3));
                ++accel_attempts;
                if (now_ms < room_at_ms) return -1;
                if (!memcmp(pb+38, fast, 3)) ++accel_fast;
                else { assert(!memcmp(pb+38, slow, 3)); ++accel_slow; }
            } else if (id == MARBLE_SSC_MSG_ENABLE_CONT && pb[5] == 91) {
                static const uint8_t rate[] = {0x22,7,0x12,5,13,0,0,0xa0,0x40};
                assert(size == 42 && !memcmp(pb+33, rate, sizeof rate));
                ++light_on;
            }
            return 0;
        }
        if (gyro_test) {
            static const uint8_t gyro[] = {9,3,0,0,0,0,0,0,0,17,4,0,0,0,0,0,0,0};
            if (!memcmp(pb+4, gyro, sizeof gyro)) {
                if (id == MARBLE_SSC_MSG_ATTR_REQ) ++gyro_attrs;
                else if (id == MARBLE_SSC_MSG_ENABLE_CONT) ++gyro_enables;
                else assert(id == MARBLE_SSC_MSG_DISABLE && gyro_test == 1);
                if (gyro_test == 1 || id != MARBLE_SSC_MSG_ENABLE_CONT) return 0;
            } else return 0;
        }
        if (id == 513) {
            // 10 Hz motion, batch and flush periods both 100000 us.
            static const uint8_t motion[] = {0x22,17,0x0a,8,8,0xa0,0x8d,6,16,0xa0,0x8d,6,
                                             0x12,5,13,0,0,0x20,0x41};
            const uint8_t *expected = motion;
            size_t length = sizeof motion;
#if MARBLE_ALS_BRIDGE
            static const uint8_t light[] = {0x22,7,0x12,5,13,0,0,0xa0,0x40};
            if (!gyro_test && (continuous == 2 || continuous == 3)) {
                expected = light;
                length = sizeof light;
            }
#endif
            assert(pb[32] == 1 && size == 33 + length && !memcmp(pb+33, expected, length));
            ++continuous;
        } else if (id == 514) {
            assert(size == 35 && pb[33] == 0x22 && !pb[34]); ++onchange;
        } else assert(id == 512 || id == 1);
        if (id == 512 && size >= 45 && pb[38] == 6 && !memcmp(pb+39, "pickup", 6))
            ++pickup_queries;
        else
            ++queries;
    }
    ++sent;
    return 0;
}
#define RX(name) channel.receive(link_ctx, name, sizeof name)
int main(void) {
    marble_ssc_display_power(0);
    marble_ssc_display_power(0);
    assert(wake_count == 1);
    marble_ssc_display_power(1);
    assert(wake_count == 2);
'''
for name, data in frames.items():
    if name.startswith('aux_') and os.getenv('MARBLE_ALS_BRIDGE') != '1':
        continue
    source += f'    uint8_t {name}[] = {{{",".join(map(str, data))}}};\n'
source += r'''
    uint32_t s[115];
    marble_ssc_enable_capture();
    marble_qrtr_start();
    marble_qrtr_slpi_start();
    channel.state(link_ctx,1); RX(hello);
    assert(sent == 2 && announcements == 1 && queries == 0);
    assert(marble_ssc_snapshot(s) && s[22] == UINT32_MAX);
    RX(available); RX(available);
    assert(queries == 4 && marble_ssc_snapshot(s) && s[48] == 400);
    RX(response); RX(broken); RX(foreign);
    assert(marble_ssc_snapshot(s) && s[25] == 1 && s[20] == 2 && !s[28] && queries == 4);
    RX(lookup); RX(lookup); RX(bad_attr); assert(marble_ssc_diagnostics(s) && !s[29]); RX(attr);
    assert(marble_ssc_diagnostics(s) && s[110] == 12500 && s[114] == 1);
    assert(marble_ssc_snapshot(s) && s[27] == 3 && s[28] == 1 && s[29] == 1);
    assert(pickup_queries == 1 && queries == 6 && s[32] == 1 && s[33] == 0x12345678 && s[34] == 2 && s[35] == 1);
    assert(s[24] == 1 && s[23] == 1 && s[19] == 4);
    RX(gyro_found); RX(ambient_light_found); RX(proximity_found);
#if MARBLE_ALS_BRIDGE
    extern uint64_t marble_light_snapshot(void);
    assert(queries == 13 && continuous == 2 && onchange == 2);
    RX(aux_found); RX(aux_wrong_rate); RX(aux_high);
    assert(queries == 14 && !marble_light_snapshot());
    RX(aux_attr); RX(aux_attr); RX(aux_found);
    assert(queries == 15 && continuous == 3 && onchange == 2);
    RX(aux_high);
    const uint64_t high = (UINT64_C(1)<<32) | 628450;
    assert(marble_light_snapshot() == high);
    RX(aux_repeat); RX(aux_old); RX(aux_nan); RX(aux_gain); RX(aux_short);
    RX(aux_unknown); RX(aux_unreliable); RX(aux_negative);
    assert(marble_light_snapshot() == high);
    RX(aux_low);
    assert(marble_light_snapshot() == ((UINT64_C(2)<<32) | 84420));
    assert(marble_ssc_diagnostics(s) && !s[94] && !s[98]);
    RX(aux_removed); RX(aux_high);
    assert(!marble_light_snapshot());
    RX(aux_found); RX(aux_attr); RX(aux_high);
    assert(marble_light_snapshot() && queries == 17);
    const unsigned extra = 5;
#else
    assert(queries == 12 && continuous == 2 && onchange == 2);
    const unsigned extra = 0;
#endif
    assert(marble_ssc_diagnostics(s) && s[108] == 15 && s[109] == 1);
    audio.receive(NULL, accel_event, sizeof accel_event);
    RX(bad_near); RX(bad_class); RX(no_time); RX(short_vector); RX(bad_number); RX(empty_event); RX(error_event);
    assert(marble_ssc_diagnostics(s) && !s[30] && !s[80] && !s[101]);
    RX(accel_event); RX(accel_event); RX(gyro_event); RX(light_event); RX(near_event);
    assert(marble_ssc_diagnostics(s) && s[30] == 4 && s[80] == 2 && s[81] == 0x23456789 && s[82] == 1);
    assert(s[84] == 1250 && (int32_t)s[85] == -2500 && !s[86]);
    assert(s[91] == 125 && s[92] == 500 && (int32_t)s[93] == -1250);
    assert(s[98] == 42500 && s[105] == 1 && s[106] == 12 && s[107] == 3);
    RX(far_event); RX(near_event);
    assert(marble_ssc_diagnostics(s) && s[30] == 5 && s[103] == 2 && !s[105] && s[106] == 55);
    RX(gone);
#if MARBLE_ALS_BRIDGE
    assert(!marble_light_snapshot());
    puts("PASS 5 Hz auxiliary ALS, malformed/stale samples, standard HID isolation, removal and reset");
#endif
    assert(marble_ssc_diagnostics(s) && !s[108] && !s[83] && !s[104]);
    assert(marble_ssc_snapshot(s) && !s[28] && !s[29] && !s[32] && !s[48]);
    RX(available); assert(queries == extra + 16); RX(lookup); RX(accel_event);
    assert(marble_ssc_diagnostics(s) && s[108] == 1 && s[30] == 6 && s[84] == 1250);
    channel.state(link_ctx,0); assert(marble_ssc_snapshot(s) && !s[16] && !s[48] && queries == extra + 18);
    uint32_t reply,found,round;
    marble_ssc_probe(&reply,&found,&round);
    assert(!reply && !found && !round && queries == extra + 18);
    channel.state(link_ctx,1); RX(hello); RX(available); RX(lookup);
    assert(pickup_queries == 3 && queries == extra + 24);
    marble_ssc_probe(&reply,&found,&round);
    assert(!reply && !found && round == 1 && queries == extra + 30);
    RX(registry_probe); RX(resampler_probe); RX(timer_probe);
    marble_ssc_probe(&reply,&found,&round);
    assert(reply == 7 && found == 6 && round == 2 && queries == extra + 34);
    for (unsigned i=0;i<40;++i) marble_ssc_probe(&reply,&found,&round);
    assert(round == 30 && queries == extra + 34+28*4);
    for (unsigned i=1;i<=60;++i) {
        if (!(i%5)) { RX(confirmed); assert(resumes == i/5); }
        else RX(response);
    }
    assert(resumes == 12);
    RX(gone); marble_ssc_probe(&reply,&found,&round);
    assert(!reply && !found && !round);
    RX(pd_other); assert(!registered && (marble_slpi_pd_status()&255)==1);
    RX(pd_service); RX(pd_service); RX(pd_wrong); RX(pd_late);
    assert(registered==1 && marble_slpi_pd_status()==0x535a0102);
    RX(pd_down); RX(pd_fake); RX(pd_stale); assert((marble_slpi_pd_status()&255)==3 && !ack);
    RX(pd_up); assert(ack==1 && marble_slpi_pd_status()==0x531fff04);
    RX(pd_gone); assert((marble_slpi_pd_status()&255)==0);
    puts("PASS SLPI PDR instance, source, transaction, path, DOWN/UP, ACK and removal");
    extern void marble_ssc_sync_display(void);
    unsigned violations = 0;
    for (unsigned cycle = 0; cycle < 2; ++cycle) {
        gyro_test = 1;
        gyro_attrs = gyro_enables = 0;
        marble_ssc_display_power(0);
        if (cycle) { channel.state(link_ctx,1); RX(hello); }
        RX(available);
        marble_ssc_sync_display();
        RX(gyro_found); RX(gyro_found);
        marble_ssc_sync_display();
        assert(gyro_attrs == 1);
        unsigned off = gyro_enables;
        gyro_test = 2;
        marble_ssc_display_power(1);
        marble_ssc_sync_display();
        marble_ssc_sync_display();
        unsigned on = gyro_enables - off;
        fprintf(stderr, "gyro cycle=%u off=%u on=%u\n", cycle, off, on);
        violations += off != 0 || on != 1;
        channel.state(link_ctx,0);
    }
    reconcile = 1;
    gyro_enables = 0;
    marble_ssc_display_power(0);
    channel.state(link_ctx,1); RX(hello); RX(available); RX(lookup); RX(gyro_found);
    assert(accel_slow == 1 && !gyro_enables && !accel_fast);
    marble_ssc_display_power(1);
    marble_ssc_sync_display();
    marble_ssc_display_power(0);
    marble_ssc_display_power(1);
    marble_ssc_sync_display();
    fprintf(stderr, "coalesced slow=%u fast=%u gyro=%u\n", accel_slow, accel_fast, gyro_enables);
    violations += accel_slow != 1 || accel_fast != 1 || gyro_enables != 1;
    channel.state(link_ctx,0);
    accel_slow = accel_fast = gyro_enables = 0;
    channel.state(link_ctx,1); RX(hello); RX(available); RX(lookup); RX(gyro_found);
    marble_ssc_sync_display();
    assert(accel_fast == 1 && !accel_slow && gyro_enables == 1);
    for (unsigned retry = 0; retry < 2; ++retry) {
        accel_fast = accel_slow = gyro_enables = 0;
        refuse_disable = 1;
        marble_ssc_display_power(0);
        marble_ssc_sync_display();
        assert(!refuse_disable && !gyro_off);
        if (retry) marble_ssc_sync_display();
        marble_ssc_display_power(1);
        marble_ssc_sync_display();
        marble_ssc_sync_display();
        fprintf(stderr, "retry=%u accel slow=%u fast=%u gyro off=%u\n",
                retry, accel_slow, accel_fast, gyro_off);
        violations += accel_slow != 1 || accel_fast != 1 || gyro_off != retry || gyro_enables != retry;
    }
#if MARBLE_ALS_BRIDGE
    RX(ambient_light_found); RX(proximity_found);
    marble_ssc_display_power(0);
    RX(aux_found); RX(aux_attr); RX(aux_attr);
    unsigned light_off = light_on;
    marble_ssc_display_power(1);
    marble_ssc_sync_display();
    marble_ssc_sync_display();
    fprintf(stderr, "late ALS off=%u on=%u\n", light_off, light_on-light_off);
    violations += light_off != 0 || light_on-light_off != 1;
#endif
    // Pending sends give the owner a 1 s service tick. No RX after discovery.
    for (unsigned scenario = 0; scenario < 3; ++scenario) {
        channel.state(link_ctx,0);
        marble_ssc_display_power(1);
        now_ms = accel_attempts = accel_attrs = accel_fast = accel_slow = 0;
        room_at_ms = scenario == 2 ? UINT32_MAX : 1000;
        channel.state(link_ctx,1); RX(hello); RX(available); RX(lookup);
        assert(accel_attrs == 1 && accel_attempts == 1 && !accel_fast && !accel_slow);
        if (scenario == 1) marble_ssc_display_power(0);
        unsigned before = wake_count;
        for (now_ms = 1000; now_ms <= 4000; now_ms += 1000) {
            marble_ssc_sync_display();
            assert(wake_count == before && accel_attrs == 1);
            violations += accel_attempts != (scenario == 2 ? 1 + now_ms / 1000 : 2)
                       || accel_fast != (scenario == 0) || accel_slow != (scenario == 1);
        }
        fprintf(stderr, "initial accel room_ms=%u attempts=%u fast=%u slow=%u\n",
                room_at_ms, accel_attempts, accel_fast, accel_slow);
    }
    assert(!violations);
    int64_t milli;
    assert(!marble_ssc_f32_bits_to_milli(0,&milli) && !milli);
    assert(!marble_ssc_f32_bits_to_milli(0x80000000,&milli) && !milli);
    assert(!marble_ssc_f32_bits_to_milli(0x59ffffff,&milli) && milli > 0);
    assert(marble_ssc_f32_bits_to_milli(0x5a7fffff,&milli) < 0);
    assert(marble_ssc_f32_bits_to_milli(0x7f800000,&milli) < 0);
    puts("PASS SLPI QRTR, 4 enables, 64-bit timestamps, invalid events, accel/gyro/ALS/proximity, reconnect");
}
'''
with tempfile.TemporaryDirectory(prefix='ssc-link-') as tmp:
    src = Path(tmp) / 'probe.c'
    src.write_text(source)
    exe = src.with_suffix('')
    flags = ['-DMARBLE_ALS_BRIDGE=1'] if os.getenv('MARBLE_ALS_BRIDGE') == '1' else []
    subprocess.run(['xcrun', 'clang', *flags, '-std=c11', '-include', 'stdbool.h', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-fno-sanitize-recover=all', '-I', PKG, src,
                    PKG/'MarbleSsc.c', PKG/'MarbleQrtr.c', PKG/'QcomQrtr.c', '-o', exe], check=True)
    subprocess.run([exe], check=True)
