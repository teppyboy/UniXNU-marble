"""Run the host sensor tests against the installed SLPI registry."""
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from target import BUILD, DEVICE, SDK

package = DEVICE / 'package'
registry = SDK / 'sensor-work/registry/vendor.bin'
with tempfile.TemporaryDirectory() as directory:
    flags = ['-I', package, '-I', BUILD / 'kernel', '-fsanitize=address,undefined']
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
