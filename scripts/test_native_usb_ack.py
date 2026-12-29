#!/usr/bin/env python3
"""Check that a failed or short firmware reply cannot trigger a cold reboot."""
from pathlib import Path
import subprocess
import tempfile

device=Path(__file__).resolve().parents[1]
source=(device/'package/MarblePkg/RootUsb.c').read_text()
reply=source[source.index('STATIC BOOLEAN Reply('):source.index('STATIC VOID Hex(')]
start=source.index('} else if (!AsciiStrCmp(Command,"reboot")) {')
body=source[start:source.index('} else Reply("FAIL","unknown command")',start)]
program=r'''
#include <cassert>
#include <cstring>
#define STATIC static
#define BOOLEAN bool
#define CONST const
#define CHAR8 char
#define UINTN size_t
#define INTN long
#define AsciiStrLen strlen
#define AsciiStrCmp strcmp
#define CopyMem memcpy
constexpr unsigned EP_IN=0x81, EfiResetCold=1, EFI_SUCCESS=0;
static char mTx[64];
static long result;
static unsigned stops,resets;
static long Transfer(unsigned ep,void *data,size_t size) {
    assert(ep==EP_IN && size==4 && !memcmp(data,"OKAY",4));
    return result;
}
struct Usb {void Stop(){++stops;}} usb,*mUsb=&usb;
struct Runtime {void ResetSystem(unsigned mode,unsigned status,unsigned size,void *data){
    assert(mode==EfiResetCold && !status && !size && !data && stops==1); ++resets;
}} runtime,*gRT=&runtime;
''' + reply + r'''
static void run() {
    const char *Command="reboot";
    do {if(false){
''' + body + r'''
    }} while(false);
}
int main(){
    for(result=-1;result<4;++result){run();assert(!stops && !resets);}
    result=4;run();assert(stops==1 && resets==1);
}
'''
with tempfile.TemporaryDirectory(prefix='native-usb-ack-') as temporary:
    path=Path(temporary);(path/'test.cpp').write_text(program)
    subprocess.run(['c++','-std=c++17','-Wall','-Wextra','-Werror',str(path/'test.cpp'),'-o',str(path/'test')],check=True)
    subprocess.run([str(path/'test')],check=True)
print('RootStage USB: cold reboot requires a complete acknowledgement')
