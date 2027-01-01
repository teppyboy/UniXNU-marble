"""Exercise the compiled NAS completion paths on rebinding and port reuse."""
import subprocess
import tempfile
import unittest
from pathlib import Path

from marble_xigua import prepare_bridge, qcom_source


def section(file, start, end):
    source = file.read_text()
    begin = source.index(start)
    return source[begin:source.index(end, begin)]


class NasCompletion(unittest.TestCase):
    def test_rebind_and_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            try:
                qcom = qcom_source()
            except ValueError as error:
                self.skipTest(str(error))
            src = prepare_bridge(qcom, root).parent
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
