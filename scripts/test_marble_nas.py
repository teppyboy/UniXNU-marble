"""Exercise the compiled NAS completion paths on rebinding and port reuse."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from marble_xigua import prepare_bridge, qcom_source


def require_qcom(test):
    try:
        return qcom_source()
    except ValueError as error:
        if 'MARBLE_QCOM_BASEBAND' in os.environ:
            raise
        test.skipTest(str(error))


def section(file, start, end):
    source = file.read_text()
    begin = source.index(start)
    return source[begin:source.index(end, begin)]


class NasCompletion(unittest.TestCase):
    def test_rebind_and_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = prepare_bridge(require_qcom(self), root).parent
            state = src / 'MarbleNasState.inc'
            owner = src / 'MarbleNasOwner.inc'
            bridge = src / 'MarbleNasBridge.inc'
            program = '#include <cassert>\n#include <cstdint>\n'
            program += section(state, 'struct NasRelay {', 'struct NasSubOwner {')
            program += r'''
struct Client { bool used; unsigned service, channel, cid; };
struct { unsigned modem_slots, generation[2]; Client client[2]; } bb_qmux =
    {2, {7,8}, {{true,3,1,17},{true,3,0,18}}};
struct { NasRelay relay[2]; } bb_nas_state;
constexpr unsigned kNasService=3, CBQ_CHANNELS=2, CBH_QMUX1=1, CBH_QMUX2=2;
constexpr unsigned CBQ_QMI_RESPONSE=2, kNasInformationUnavailable=0x4a, kNasReadTimeout=500;
uint8_t bb_out[32];
unsigned replies;
bool current=true;
bool mnRelayCurrent(const NasRelay &) { return current; }
unsigned cbq_private_message(unsigned type,unsigned txn,unsigned msg,unsigned service,
                             unsigned cid,unsigned error,const void *,unsigned,uint8_t *,unsigned) {
    assert(type==2 && txn==32 && msg==0x44 && service==3 && cid==17 && error==0x4a);
    return 1;
}
void bb_push(unsigned channel,const void *,unsigned n) {
    assert(channel==CBH_QMUX2 && n==1);
    ++replies;
}
'''
            program += section(owner, 'static void mnRejectRelay(', 'static bool mnRelayCurrent(')
            program += section(bridge, 'static void mnFinishRelays(', 'static uint64_t mnCookie(')
            program += section(state, 'void bb_nas_relay_expire(uint32_t now, bool closing, unsigned match_sub = 2)\n{',
                               'void bb_nas_owner_release(')
            program += r'''
int main() {
    auto &e = bb_nas_state.relay[0];
    const NasRelay request = {1,32,0x44,0,7,0,100};
    e=request;
    bb_nas_relay_expire(599,false);
    assert(e.modem_txn && !replies);
    bb_nas_relay_expire(600,false);
    mnFinishRelays(0);
    assert(!e.modem_txn && replies==1);
    e=request;
    current=false;
    mnFinishRelays(1);
    assert(e.modem_txn);
    mnFinishRelays(0);
    assert(!e.modem_txn && replies==2);
    e=request;
    ++bb_qmux.generation[0];
    bb_nas_relay_expire(110,true);
    assert(!e.modem_txn && replies==2);
    e=request;
    e.slot=2;
    mnFinishRelays(2);
    assert(!e.modem_txn && replies==2);
}
'''
            exe = root / 'nas'
            subprocess.run(['clang++', '-std=c++17', '-Wall', '-Werror', '-x', 'c++', '-', '-o', exe],
                           input=program, text=True, check=True)
            subprocess.run([exe], check=True)

    def test_voice_domain_handover(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = prepare_bridge(require_qcom(self), root).parent
            program = r'''
#include <cassert>
#include "XiguaNasImsPref.h"
struct Owner {
    bool registered;
    unsigned epoch;
    XiguaNasImsPrefState ims_pref;
};
struct { Owner owners[2]; } bb_nas_state;
struct { unsigned epoch; } bb_native_control{1};
static bool live=true;
static bool mnCurrent(unsigned sub,const Owner &) {return sub==0;}
static bool mtCellularVoice(unsigned,unsigned) {return live;}
static bool bb_nas_control_ready(unsigned) {return true;}
static unsigned bb_now_ms() {return 42;}
'''
            program += section(src/'MarbleNasBridge.inc', 'static void mnVoiceDomain(',
                               '// Both subscriptions can use QMUX1.')
            program += r'''
int main() {
    auto &o=bb_nas_state.owners[0];
    o.registered=true; o.epoch=1;
    uint8_t lte[]={4,1,0,0x4e,0,17,0, 0x14,3,0,2,0,0, 0x19,4,0,1,2,1,2, 0x21,1,0,1};
    auto test=[&](unsigned expected) {
        lte[17]=lte[19]=2;
        mnVoiceDomain(0,lte,sizeof lte);
        assert(lte[17]==expected && lte[19]==expected);
    };
    test(3);
    live=false; test(2); live=true;
    o.epoch=2; test(2); o.epoch=1;
    lte[10]=0; test(2); lte[10]=2;
    lte[23]=0; test(2); lte[23]=1;
    // A partial indication may reuse same-owner VoPS, a full response cannot.
    lte[20]=0x7e; o.ims_pref.lte_service=o.ims_pref.lte_vops=1;
    test(3);
    lte[0]=2; lte[3]=0x4d; test(2);
    uint8_t nr[]={4,1,0,0x4e,0,17,0, 0x4c,3,0,2,0,0, 0x4d,4,0,1,2,1,2, 0x5a,1,0,1};
    mnVoiceDomain(0,nr,sizeof nr);
    assert(nr[17]==3 && nr[19]==3);
    assert(o.ims_pref.nr_service==0);
}
'''
            exe = root / 'domain'
            subprocess.run(['clang++','-std=c++17','-Wall','-Werror','-I',src,
                            '-x','c++','-','-o',exe], input=program, text=True, check=True)
            subprocess.run([exe], check=True)

    def test_operator_refresh_on_same_plmn(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = prepare_bridge(require_qcom(self), root).parent
            owner = src / 'MarbleNasOwner.inc'
            program = r'''
#include <cassert>
#include "XiguaNasImsPref.h"
struct NasSubOwner {
    XiguaNasImsPrefState ims_pref;
    bool plmn_valid,pending,opname_pending,signal_pending,signal_due,register_pending;
    bool opname_queried;
    unsigned opname_attempts,due;
};
static unsigned native_xigua_carrier[4]={0,0,0,1};
static bool mtCellularVoice(unsigned,unsigned) {return true;}
'''
            program += section(owner, '// AP activation', 'static bool mnAliasAllowed')
            program += section(owner, 'static void mnUpdatePresentation(', 'static void mnRefresh(')
            program += r'''
int main() {
    NasSubOwner o{};
    o.plmn_valid=true;
    o.ims_pref.nr_service=o.ims_pref.nr_vops=1;
    mnUpdatePresentation(0,o,100);
    assert(o.due==100 && mnPresentation[0].voice);
    mnUpdatePresentation(0,o,1100);
    assert(!o.opname_queried && o.due==1100);
    o.opname_queried=true; o.opname_attempts=3;
    o.ims_pref.nr_service=0;
    o.ims_pref.lte_service=o.ims_pref.lte_vops=1;
    mnUpdatePresentation(0,o,1200);
    assert(mnPresentation[0].voice && o.opname_queried);
    o.signal_pending=true;
    mnUpdatePresentation(0,o,2200);
    assert(o.opname_queried);
    o.signal_pending=false;
    mnUpdatePresentation(0,o,2250);
    assert(!o.opname_queried && !o.opname_attempts && o.due==2250);
    o.plmn_valid=false;
    mnUpdatePresentation(0,o,2300);
    assert(!mnPresentation[0].refreshName && !mnPresentation[0].serviceMask);
    assert(!mnPresentation[1].refreshName);
}
'''
            exe = root / 'presentation'
            subprocess.run(['clang++', '-std=c++17', '-Wall', '-Werror', '-I', src,
                            '-x', 'c++', '-', '-o', exe], input=program, text=True, check=True)
            subprocess.run([exe], check=True)

    def test_subscription_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = prepare_bridge(require_qcom(self), root).parent
            state = src / 'MarbleNasState.inc'
            program = r'''
#include <cassert>
#include "XiguaNasImsPref.h"
struct NasSubOwner {
    bool syspref_pending, syspref_set_pending;
    enum Selection { Read, SetUsage, Verify, Done } selection;
    unsigned due;
};
static unsigned observed;
static void marble_nas_selection(unsigned, unsigned, unsigned, unsigned, unsigned, unsigned bands) {
    observed=bands;
}
static bool reply(NasSubOwner &o, const uint8_t *sdu, unsigned bytes, unsigned rc) {
    unsigned sub=0, now=123;
'''
            program += section(state, '    if (o.syspref_pending || o.syspref_set_pending) {',
                               '    if (message == kNasGetSignal && o.signal_pending)')
            program += r'''
    return false;
}
int main() {
    uint8_t request[32]={};
    const uint8_t expected[]={0,5,0,0x33,0,11,0,0x17,1,0,0,0x21,4,0,2,0,0,0};
    assert(xigua_nas_build_syspref_data_centric(5,request,sizeof request)==sizeof expected);
    assert(!memcmp(request,expected,sizeof expected));
    uint8_t msg[88]={2,1,0,0x34,0,81,0,2,4,0,0,0,0,0,0x1f,4,0,1,0,0,0,0x2c,64,0,0x81};
    msg[24+9]=0x20;
    NasSubOwner o={};
    o.syspref_pending=true;
    assert(reply(o,msg,sizeof msg,0) && observed==7 && o.selection==NasSubOwner::SetUsage);
    o.syspref_set_pending=true;
    assert(reply(o,msg,sizeof msg,0) && o.selection==NasSubOwner::Verify);
    o.syspref_pending=true;
    assert(reply(o,msg,sizeof msg,0) && o.selection==NasSubOwner::Done);
    for (unsigned usage : {0u,1u,2u}) {
        o={};o.syspref_pending=true;msg[17]=usage;msg[33]=0;
        assert(reply(o,msg,sizeof msg,usage==1) && observed==3 && o.selection==NasSubOwner::Done);
    }
}
'''
            exe = root / 'selection'
            subprocess.run(['clang++', '-std=c++17', '-Wall', '-Werror', '-I', src,
                            '-include', 'initializer_list', '-x', 'c++', '-', '-o', exe],
                           input=program, text=True, check=True)
            subprocess.run([exe], check=True)
