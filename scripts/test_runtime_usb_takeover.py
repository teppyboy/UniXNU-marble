#!/usr/bin/env python3
"""Exercise firmware-to-XDCI takeover order and fail-closed hardware setup."""
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
source = (root / 'package/MarbleUsb.cpp').read_text()
body = source[source.index('bool hardwareStart() {'):source.index('void cableWorker(')]
harness = r'''
#include <cassert>
#include <cstdint>
#include <cstring>
#include "Protocol/RootStage.h"
static ROOT_STAGE_TABLE stageTable;
static const ROOT_STAGE_TABLE *native_resident_table(){return &stageTable;}
static uint32_t native_usb_stats[54],gPhyCalibration[13],gFirmwareHsVbus,gFirmwareSsVbus;
static bool gCoreClocked,gPhyInitialized;
static unsigned failAt,step;
''' + source[source.index('constexpr unsigned kHsPhyControl='):source.index('struct Region')] + r'''
constexpr unsigned kCore=0;
static struct Region {uint32_t va[1024];} gGcc,gScratch,gPhy,gCoreMap;
static void stage(unsigned n){native_usb_stats[0]=n;}
static bool advance(unsigned n){assert(++step==n);return failAt!=n;}
static bool mapRegion(Region &,unsigned,unsigned){return advance(step+1);}
static bool powerRails(){return advance(5);}
static bool boardClocks(){return advance(6);}
static void vbusOverride(bool on){assert(!on && gCoreClocked);advance(7);}
static void resetCore(){advance(8);}
static bool smmuIdentity(){return advance(9);}
static bool repeater(){return advance(10);}
static void resetPhy(){advance(11);}
static void initializePhy(){assert(!gPhyInitialized);advance(12);}
'''
cases = r'''
int main(){
    gScratch.va[kHsPhyControl]=kHsVbusOverride|3;
    gScratch.va[kSsPhyControl]=kSsPowerPresent|5;
    gCoreMap.va[0x120/4]=0x12345678;
    for(failAt=1;failAt<=10;++failAt){
        if(failAt==7 || failAt==8)continue;
        step=0;gCoreClocked=false;
        assert(!hardwareStart() && step==failAt && !gPhyInitialized);
        assert(gCoreClocked==(failAt>=9));
    }
    assert(!native_usb_stats[45]);
    uint32_t calibration[13]={ROOT_STAGE_USB_PHY_CALIBRATION_MAGIC,1,2,3,4,5,6,7,8,9,10,11,12};
    static_assert(sizeof(stageTable.UsbHost.Reserved)>=sizeof(calibration));
    memcpy(stageTable.UsbHost.Reserved,calibration,sizeof(calibration));
    step=failAt=0;gCoreClocked=false;
    assert(hardwareStart() && step==12 && gPhyInitialized && gCoreClocked);
    assert(gFirmwareHsVbus==kHsVbusOverride && gFirmwareSsVbus==kSsPowerPresent);
    assert(native_usb_stats[45] && native_usb_stats[49]==11 && native_usb_stats[50]==12);
    assert(native_usb_stats[0]==9 && native_usb_stats[1]==0x12345678);
}
'''
with tempfile.TemporaryDirectory(prefix='runtime-usb-takeover-') as temporary:
    directory = Path(temporary)
    program = directory / 'takeover.cpp'
    program.write_text(harness + body + cases)
    binary = directory / 'takeover'
    subprocess.run(['c++', '-std=c++17', '-Wall', '-Wextra', '-Werror', '-I', str(root / 'package'),
                    str(program), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
print('Marble USB: takeover ordering, eight failure paths, VBUS preservation and calibration passed')
