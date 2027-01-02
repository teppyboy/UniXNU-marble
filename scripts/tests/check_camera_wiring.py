"""Compare compiled board routes with the pinned LineageOS Marble camera overlay."""
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

repo = Path(__file__).resolve().parents[2]
if len(sys.argv) > 1:
    source = Path(sys.argv[1]) / 'qcom/camera/marble-sm7475-camera-sensor.dtsi'
elif os.environ.get('MARBLE_CAMERA_DTSI'):
    source = Path(os.environ['MARBLE_CAMERA_DTSI'])
else:
    local = repo / 'outputs/UniXNU_marble/inputs/camera/marble-sm7475-camera-sensor.dtsi'
    source = local if local.exists() else repo.parent / 'upstream/marble-lineage-dt/qcom/camera/marble-sm7475-camera-sensor.dtsi'
data = source.read_bytes()
if hashlib.sha256(data).hexdigest() != 'd690a1347da51391afa574e827c6be2526a7f99be24881c695816e426a84e13c':
    raise SystemExit('Expected LineageOS android_kernel_xiaomi_sm8450-devicetrees at 27ed19d911349c27e341de5590cb405d7a1b1697')
expected = []
for cci, block in re.findall(r'^&cam_cci(\d+) \{(.*?)^\};', data.decode(), re.M | re.S):
    for slot, node in re.findall(r'qcom,cam-sensor(\d+) \{(.*?)\};', block, re.S):
        assert int(slot) == len(expected)
        assert f'cell-index = <{slot}>;' in node and 'status = "ok";' in node
        assert 'gpio-reset = <1>;' in node
        clock_pin, reset_pin = re.findall(r'<&tlmm (\d+) GPIO_ACTIVE_HIGH>', node)
        master = re.search(r'cci-master = <CCI_MASTER_(\d+)>', node)[1]
        phy = re.search(r'csiphy-sd-index = <(\d+)>', node)[1]
        mclk = re.search(r'CAM_CC_MCLK(\d+)_CLK', node)[1]
        hz = re.search(r'clock-rates = <(\d+)>', node)[1]
        expected.append(' '.join((cci, master, phy, mclk, clock_pin, reset_pin, hz)))
assert len(expected) == 4
with tempfile.TemporaryDirectory() as tmp:
    exe = Path(tmp) / 'routes'
    subprocess.run(['clang', '-std=c11', '-Wall', '-Wextra', '-Werror', '-I', repo/'package',
                    '-x', 'c', '-', '-o', exe], check=True, text=True, input=r'''
#include <stdio.h>
#include "MarbleCameraWiring.h"
int main(void) {
    for (size_t i=0; i<sizeof(marble_camera_routes)/sizeof(marble_camera_routes[0]); ++i) {
        const struct MarbleCameraRoute *r = &marble_camera_routes[i];
        printf("%u %u %u %u %u %u %u\n", r->cci, r->master, r->csiphy, r->mclk,
               r->mclk_gpio, r->reset_gpio, r->mclk_hz);
    }
}
''')
    assert subprocess.check_output([exe], text=True).splitlines() == expected
print('Marble: four camera routes match the pinned SM7475 DTSI')
