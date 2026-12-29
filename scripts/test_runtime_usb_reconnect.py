#!/usr/bin/env python3
"""Exercise AppleUSBXDCI power cycling and PHY clock restoration on replug."""
from pathlib import Path
import subprocess
import tempfile

device = Path(__file__).resolve().parents[1]
source = (device / 'package/MarbleUsb.cpp').read_text()

def section(start, end):
    pos = source.index(start)
    return source[pos:source.index(end, pos)]

program = r'''
#include <cassert>
#include <cstdint>
#include "RuntimeUsbRegisters.h"
using IOReturn=int;
constexpr int kIOReturnNotReady=-1,kIOReturnTimeout=-2,kIOReturnSuccess=0;
static bool gStopping,gPhyInitialized,clocks=true,stopDuringResume;
static unsigned delay;
static uint32_t native_usb_stats[54];
static struct {uint32_t va[1024];} gScratch;
static void barrier() {}
static void IODelay(unsigned us) {delay+=us;}
static bool boardClocks() {if(stopDuringResume)gStopping=true;return clocks;}
''' + section('constexpr unsigned kHsPhyControl=', 'struct Region') + section(
    'void vbusOverride(bool on)', 'bool boardClocks();') + section(
    'constexpr uint32_t kUtmiClockSelect', 'void initializePhy() {') + r'''
struct Family {
    virtual IOReturn XDCI_POWER_ON()=0;
    virtual IOReturn XDCI_POWER_OFF()=0;
};
struct Controller:Family {
    uint32_t regs[1024]{};
    uint32_t read(unsigned offset){return regs[offset/4];}
    void write(unsigned offset,uint32_t value){regs[offset/4]=value;}
''' + section('    bool recoveryUsed =', '    IOReturn resetController()') + section(
    '    IOReturn XDCI_POWER_ON()', '    // One event buffer') + r'''
};
int main(){
    Controller c;
    auto &hs=gScratch.va[kHsPhyControl], &ss=gScratch.va[kSsPhyControl];
    auto &clock=gScratch.va[0x808/4];
    hs=17;ss=5;clock=kUtmiClockDisable|0x400;
    assert(c.XDCI_POWER_ON()==kIOReturnNotReady && !delay);
    gPhyInitialized=true;clocks=false;
    assert(c.XDCI_POWER_ON()==kIOReturnTimeout && hs==17 && ss==5);
    clocks=true;c.regs[0x200/4]=0x154;c.regs[0x2c0/4]=0x20011;
    for(unsigned i=0;i<2;++i){
        c.recoveryUsed=true;
        assert(!c.XDCI_POWER_ON() && !c.recoveryUsed);
        assert(clock==(0x400|kUtmiClockSelect) && delay==2000);
        assert(hs==(17|kHsVbusOverride) && ss==(5|kSsPowerPresent));
        assert(c.regs[0x200/4]==0x14 && c.regs[0x2c0/4]==0x11);
        assert(!c.XDCI_POWER_OFF() && hs==17 && ss==5);
    }
    stopDuringResume=true;
    assert(c.XDCI_POWER_ON()==kIOReturnNotReady && hs==17 && ss==5);
    assert(native_usb_stats[12]==5 && native_usb_stats[13]==2);
}
'''
with tempfile.TemporaryDirectory(prefix='runtime-usb-reconnect-') as temporary:
    path = Path(temporary)
    (path / 'test.cpp').write_text(program)
    subprocess.run(['c++', '-std=c++17', '-Wall', '-Wextra', '-Werror', '-I', str(device / 'package'),
                    str(path / 'test.cpp'), '-o', str(path / 'test')], check=True)
    subprocess.run([str(path / 'test')], check=True)
print('AppleUSBXDCI: reconnect, clock loss, suspended pipes and stop during resume passed')
