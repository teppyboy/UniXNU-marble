"""Validate Marble camera capture header checks without the external HackiOS tree."""
from pathlib import Path
import struct
import subprocess
import tempfile

repo = Path(__file__).resolve().parents[2]
with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    (tmp / 'camera_isp.h').write_text(r'''
#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
#define HAKIOS_CAMERA_MAGIC "RWFRAME1"
#define HAKIOS_CAMERA_DEVICE "/dev/hakios-camera"
struct hakios_camera_frame {
    char magic[8];
    uint32_t header_bytes, format, width, height, stride, bayer, black;
    uint32_t reserved;
    uint64_t sequence;
    uint8_t reserved2[44];
    uint32_t sensor;
    uint8_t pad[24];
};
struct isp { int unused; };
static inline void isp_init(struct isp *isp) { memset(isp, 0, sizeof(*isp)); }
static inline bool isp_frame_readable(const struct hakios_camera_frame *f) {
    return f->format == 1 && f->stride >= f->width;
}
static inline void isp_render_bgra(const struct isp *isp, const struct hakios_camera_frame *f,
                                   const uint8_t *raw, uint8_t *out, size_t out_stride,
                                   uint32_t w, uint32_t h, uint32_t x, uint32_t y) {
    (void)isp; (void)f; (void)raw; (void)x; (void)y;
    for (uint32_t row = 0; row < h; ++row)
        for (uint32_t col = 0; col < w; ++col) {
            out[row * out_stride + col * 4 + 0] = 128;
            out[row * out_stride + col * 4 + 1] = 128;
            out[row * out_stride + col * 4 + 2] = 128;
            out[row * out_stride + col * 4 + 3] = 255;
        }
}
''')
    exe = tmp / 'capture'
    subprocess.run(['clang', '-std=gnu11', '-Wall', '-Wextra', '-Werror', '-fsanitize=address,undefined',
                    '-I', tmp, '-I', repo / 'hal', '-I', repo / 'package',
                    repo / 'scripts/capture_marble_camera.c', '-o', exe], check=True)

    def record(sensor=0, stride=24, sequence=1, width=16, height=12, bayer=0, black=64,
               magic=b'RWFRAME1', header_bytes=120, fmt=1):
        header = bytearray(120)
        struct.pack_into('<8s7I4xQ', header, 0, magic, header_bytes, fmt, width, height,
                         stride, bayer, black, sequence)
        struct.pack_into('<I', header, 92, sensor)
        return bytes(header)

    raw = bytes([128]) * 288

    def run(data, valid):
        result = subprocess.run([exe, '-'], input=data, capture_output=True)
        assert result.returncode == (0 if valid else 1), result.stderr
        if valid:
            assert len(result.stdout) == 8 * 6 * 4
        else:
            assert not result.stdout

    # Standard stdin record framing: [header][payload].
    for i in range(4):
        run(record(sensor=i) + raw, True)
    for data in (record(bayer=4) + raw, record(black=1023) + raw, record(black=5000) + raw,
                 record(width=15) + raw, record(height=11) + raw, record(stride=0) + raw,
                 record(stride=19) + raw, record(magic=b'XWFRAME1') + raw,
                 record(header_bytes=116) + raw, record(fmt=2) + raw,
                 record(sequence=0) + raw, record(sensor=4) + raw,
                 record() + raw[:-1], record()[:-1]):
        run(data, False)

    # Device path: partial reads must still assemble one record.
    peer = tmp / 'peer.c'
    peer.write_text(r'''
#include <unistd.h>
#include <fcntl.h>
#include <string.h>
#include <errno.h>
static unsigned calls;
int camera_open(const char *path, int flags, ...) {
    return !strcmp(path, "/dev/hakios-camera") && flags == (O_RDONLY | O_CLOEXEC) ? dup(0) : -1;
}
ssize_t camera_read(int fd, void *data, size_t bytes) {
    if (fd < 0) { errno = EBADF; return -1; }
    calls++;
    if (calls == 1) { errno = EINTR; return -1; }
    if (calls == 2) return read(fd, data, bytes / 2);
    if (calls == 3) return read(fd, data, bytes - 0);
    return read(fd, data, bytes > 64 ? 64 : bytes);
}
''')
    obj = tmp / 'capture.o'
    flags = ['clang', '-std=gnu11', '-Wall', '-Wextra', '-Werror', '-fsanitize=address,undefined',
             '-I', tmp, '-I', repo / 'hal', '-I', repo / 'package']
    subprocess.run([*flags, '-Dopen=camera_open', '-Dread=camera_read', '-c',
                    repo / 'scripts/capture_marble_camera.c', '-o', obj], check=True)
    subprocess.run([*flags, obj, peer, '-o', exe], check=True)
    # Single standard record [header][payload]: the device path must not need a second header.
    result = subprocess.run([exe], input=record() + raw, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert len(result.stdout) == 8 * 6 * 4
    # A second record fed after the first must not be consumed.
    result = subprocess.run([exe], input=record() + raw + record(sequence=2) + raw, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert len(result.stdout) == 8 * 6 * 4
    # Short payload on the device path still fails cleanly.
    result = subprocess.run([exe], input=record() + raw[:-1], capture_output=True)
    assert result.returncode == 1, result.stderr
    assert not result.stdout

    # Direct MarbleCameraPreview.h validation cases.
    (tmp / 'preview_test.c').write_text(r'''
#include "MarbleCameraPreview.h"
#include <assert.h>
#include <string.h>
int main(void) {
    struct isp isp;
    isp_init(&isp);
    struct hakios_camera_frame f = {.header_bytes = sizeof(f), .format = 1,
        .width = 16, .height = 12, .stride = 24, .bayer = 0, .black = 64};
    memcpy(f.magic, HAKIOS_CAMERA_MAGIC, 8);
    uint8_t raw[288], out[8 * 6 * 4];
    memset(raw, 128, sizeof(raw));
    assert(marble_preview(&isp, &f, raw, sizeof(raw), out, sizeof(out), 8, 6));
    assert(!marble_preview(&isp, &f, raw, 287, out, sizeof(out), 8, 6));
    assert(!marble_preview(&isp, &f, raw, 288, out, sizeof(out) - 1, 8, 6));
    f.bayer = 4;
    assert(!marble_preview(&isp, &f, raw, sizeof(raw), out, sizeof(out), 8, 6));
    f.bayer = 0; f.black = 1023;
    assert(!marble_preview(&isp, &f, raw, sizeof(raw), out, sizeof(out), 8, 6));
    f.black = 64; f.stride = 0;
    assert(!marble_preview(&isp, &f, raw, sizeof(raw), out, sizeof(out), 8, 6));
    f.stride = 24; f.width = 15;
    assert(!marble_preview(&isp, &f, raw, sizeof(raw), out, sizeof(out), 8, 6));
    return 0;
}
''')
    preview = tmp / 'preview_test'
    subprocess.run(['clang', '-std=gnu11', '-Wall', '-Wextra', '-Werror', '-fsanitize=address,undefined',
                    '-I', tmp, '-I', repo / 'hal', tmp / 'preview_test.c', '-o', preview], check=True)
    subprocess.run([preview], check=True)
print('Camera header: bayer/black, odd dimensions, zero stride, short reads, preview validation and partial device reads passed')
