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
    def record(sensor=0, stride=24, sequence=1, magic=b'RWFRAME1', header_bytes=120, fmt=1,
               width=16, height=12):
        header = bytearray(120)
        struct.pack_into('<8s7I4xQ', header, 0, magic, header_bytes, width, height,
                         stride, fmt, 0, 64, sequence)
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
    # Standard record framing on stdin: [header][payload].
    for i in range(4):
        run(record(sensor=i)+raw, True)
    for data in (b'', record()[:-1], record()+raw[:-1], record(sensor=4)+raw,
                 record(stride=0xffffffff)+raw, record(stride=0)+raw,
                 record(sequence=0)+raw, record(magic=b'XWFRAME1')+raw,
                 record(header_bytes=116)+raw, record(fmt=2)+raw,
                 record(width=15)+raw, record(height=11)+raw):
        run(data, False)
    # A device read returns one standard record: [header][payload]. Feeding only one
    # header proves the device path never expects a second header.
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
    for i in range(4):
        result = subprocess.run([exe], input=record(sensor=i)+raw, capture_output=True)
        assert result.returncode == 0, result.stderr
        assert len(result.stdout) == 192
    for data in (record(sensor=4)+raw, record(stride=19)+raw, record(stride=0)+raw,
                 record(sequence=0)+raw, record(magic=b'XWFRAME1')+raw,
                 record(header_bytes=116)+raw, record(fmt=2)+raw,
                 record(width=15)+raw, record(height=11)+raw,
                 record()+raw[:-1], record()[:-1]):
        result = subprocess.run([exe], input=data, capture_output=True)
        assert result.returncode == 1, result.stderr
        assert not result.stdout
print('Camera capture: four slots, standard stdin/device records, malformed headers and short payloads passed')
