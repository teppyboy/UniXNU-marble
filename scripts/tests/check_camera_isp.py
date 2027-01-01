"""Check marble's RAW10 preview adapter against the real HackiOS ISP."""
from pathlib import Path
import subprocess
import sys
import tempfile

repo = Path(__file__).resolve().parents[2]
isp = repo.parent / 'hackios/components/camera/src'
if not isp.is_dir():
    print(f'SKIP camera_isp: sibling HackiOS checkout missing at {isp}')
    sys.exit(0)
with tempfile.TemporaryDirectory() as tmp:
    binary = Path(tmp)/'camera'
    subprocess.run(['clang', '-std=gnu11', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-I', isp, '-I', repo/'hal',
                    isp/'camera_isp.c', '-x', 'c', '-', '-lm', '-o', binary], check=True, text=True, input=r'''
#include "MarbleCameraPreview.h"
#include <assert.h>
#include <string.h>
int main(void) {
    struct isp isp;
    isp_init(&isp);
    struct hakios_camera_frame f = {.header_bytes=sizeof(f),
        .width=16, .height=12, .format=1, .stride=24, .black=64};
    _Static_assert(sizeof(HAKIOS_CAMERA_MAGIC)-1 == sizeof(f.magic), "camera magic length");
    memcpy(f.magic, HAKIOS_CAMERA_MAGIC, sizeof(f.magic));
    uint8_t raw[288], out[8*6*4];
    memset(raw, 128, sizeof(raw));
    for (unsigned b=0; b<4; ++b) {
        f.bayer=b;
        memset(out, 0, sizeof(out));
        assert(marble_preview(&isp,&f,raw,sizeof(raw),out,sizeof(out),8,6));
        assert(out[3]==255 && out[0]>0 && out[0]==out[1] && out[1]==out[2]);
    }
    assert(!marble_preview(&isp,&f,raw,287,out,sizeof(out),8,6));
    assert(!marble_preview(&isp,&f,raw,288,out,sizeof(out)-1,8,6));
    assert(!marble_preview(&isp,&f,raw,288,out,sizeof(out),0,6));
    f.bayer=4;
    assert(!marble_preview(&isp,&f,raw,288,out,sizeof(out),8,6));
    f.bayer=0; f.stride=19;
    assert(!marble_preview(&isp,&f,raw,288,out,sizeof(out),8,6));
}
''')
    subprocess.run([binary], check=True)
