"""Feed independent HackiOS camera records through the actual capture executable."""
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile

repo = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(repo / 'scripts'))
from marble_workspace import WORKSPACE

candidates = [
    *([Path(os.environ['MARBLE_HACKIOS']) / 'components/camera/src'] if os.environ.get('MARBLE_HACKIOS') else []),
    repo.parent / 'hackios/components/camera/src',
    WORKSPACE / 'work/hackios/components/camera/src',
]
isp = next((c for c in candidates if c.is_dir()), candidates[0])
if not isp.is_dir():
    print(f'SKIP camera_capture: HackiOS checkout missing at {candidates}')
    sys.exit(0)
with tempfile.TemporaryDirectory() as tmp:
    exe = Path(tmp)/'capture'
    subprocess.run(['clang', '-std=gnu11', '-Wall', '-Wextra', '-Werror', '-fsanitize=address,undefined',
                    '-I', isp, '-I', repo/'hal', '-I', repo/'package', repo/'scripts/capture_marble_camera.c',
                    isp/'camera_isp.c', '-lm', '-o', exe], check=True)
    def record(sensor=0, stride=24, sequence=1):
        header = bytearray(120)
        struct.pack_into('<8s7I4xQ', header, 0, b'RWFRAME1', 120, 16, 12, stride, 1, 0, 64, sequence)
        struct.pack_into('<I', header, 92, sensor)
        return bytes(header)
    raw = bytes([128])*288
    def run(data, valid):
        result = subprocess.run([exe, '-'], input=data, capture_output=True)
        assert result.returncode == (0 if valid else 1), result.stderr
        if valid:
            assert len(result.stdout) == 8*6*4 and result.stdout[3::4] == bytes([255])*48
        else:
            assert not result.stdout
    for i in range(4):
        run(record(i)+raw, True)
    for data in (b'', record()[:-1], record()+raw[:-1], record(4)+raw, record(stride=0xffffffff),
                 record(sequence=0)+raw, b'X'+record()[1:]+raw):
        run(data, False)
    # A device read returns a fresh record each time, unlike a saved frame.
    peer = Path(tmp)/'peer.c'
    peer.write_text(r'''
#include <unistd.h>
#include <fcntl.h>
#include <string.h>
#include <errno.h>
int camera_open(const char *path, int flags, ...) {
    return !strcmp(path, "/dev/hakios-camera") && flags == (O_RDONLY | O_CLOEXEC) ? dup(0) : -1;
}
ssize_t camera_read(int fd, void *data, size_t bytes) {
    if (fd < 0) {errno=EBADF;return -1;}
    return read(fd, data, bytes);
}
''')
    obj = Path(tmp)/'capture.o'
    flags = ['clang', '-std=gnu11', '-Wall', '-Wextra', '-Werror', '-fsanitize=address,undefined',
             '-I', isp, '-I', repo/'hal', '-I', repo/'package']
    subprocess.run([*flags, '-Dopen=camera_open', '-Dread=camera_read', '-c',
                    repo/'scripts/capture_marble_camera.c', '-o', obj], check=True)
    subprocess.run([*flags, obj, peer, isp/'camera_isp.c', '-lm', '-o', exe], check=True)
    for second, valid in [(record(sequence=2)+raw, True), (record(1)+raw, False),
                          (record(stride=25)+raw, False), (record()+raw[:-1], False)]:
        result = subprocess.run([exe], input=record()+second, capture_output=True)
        assert result.returncode == (0 if valid else 1), result.stderr
        assert len(result.stdout) == (192 if valid else 0)
print('Camera capture: four slots, seven malformed records and four device-read cases passed')
