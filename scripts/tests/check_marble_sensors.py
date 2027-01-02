"""Run the host sensor tests against the installed SLPI registry."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from target import BUILD, DEVICE, SDK

package = DEVICE / 'package'
registry = SDK / 'sensor-work/registry/vendor.bin'
kernel_inc = BUILD / 'kernel'
if not (kernel_inc / 'xigua/XiguaFastrpcWire.h').is_file() and os.environ.get('MARBLE_OUTPUT'):
    candidate = Path(os.environ['MARBLE_OUTPUT']) / 'build/kernel'
    if (candidate / 'xigua/XiguaFastrpcWire.h').is_file():
        kernel_inc = candidate
with tempfile.TemporaryDirectory() as directory:
    if not (kernel_inc / 'xigua/XiguaFastrpcWire.h').is_file():
        from marble_xigua import qcom_source, stage_xigua
        stage_xigua(qcom_source(), Path(directory))
        kernel_inc = Path(directory)
    flags = ['-I', package, '-I', kernel_inc, '-fsanitize=address,undefined']
    for name in ('marble_pickup', 'marble_motion26', 'marble_sensor_hid',
                 'marble_sensor_listener', 'marble_sensor_service', 'marble_sensor_rpc'):
        exe = Path(directory) / name
        if name == 'marble_pickup':
            command = ['clang', '-std=c11', '-ffunction-sections', '-Wl,-dead_strip',
                       package / 'tests/marble_pickup.c', package / 'MarbleSsc.c', package / 'QcomQrtr.c']
        else:
            command = ['clang++', '-std=c++17', package / 'tests' / (name + '.cpp')]
        subprocess.run(['xcrun', *command, *flags, '-o', exe], check=True)
        subprocess.run([exe, registry] if name == 'marble_sensor_service' else [exe], check=True)
