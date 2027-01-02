// SPDX-License-Identifier: BSD-2-Clause-Patent
// Read one HackiOS camera frame (or a saved record on stdin), emit half-size BGRA.
//
// Stream framing: one record is exactly [struct hakios_camera_frame header (120 bytes)]
// followed by [stride * height bytes of packed RAW10 payload]. Device and saved-stdin
// paths both consume one such record: the header is read and validated first, then
// exactly stride * height payload bytes are read into the buffer right after it.
#include <errno.h>
#include <fcntl.h>
#include <stddef.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
#include "MarbleCameraPreview.h"
#include "MarbleCameraWiring.h"

_Static_assert(sizeof(struct hakios_camera_frame) == 120,
               "struct hakios_camera_frame ABI size changed");
_Static_assert(offsetof(struct hakios_camera_frame, header_bytes) == 8,
               "struct hakios_camera_frame header_bytes offset changed");
_Static_assert(offsetof(struct hakios_camera_frame, sensor) == 92,
               "struct hakios_camera_frame sensor offset changed");

static bool valid_header(const struct hakios_camera_frame *h)
{
    if (memcmp(h->magic, HAKIOS_CAMERA_MAGIC, 8) || h->header_bytes != sizeof(*h) ||
        h->format != 1u ||
        h->sensor >= sizeof(marble_camera_routes)/sizeof(marble_camera_routes[0]) ||
        !h->sequence || h->bayer > 3 || h->black >= 1023 ||
        !h->width || !h->height || (h->width & 1u) || (h->height & 1u) ||
        !h->stride || h->width > 8192 || h->height > 8192)
        return false;
    const uint64_t min_stride = ((uint64_t)h->width * 10u + 7u) / 8u;
    return h->stride >= min_stride && isp_frame_readable(h) &&
           (uint64_t)h->stride * h->height <= (64u << 20);
}

static bool read_exact(int fd, void *buffer, size_t bytes, bool from_stdin)
{
    uint8_t *p = (uint8_t *)buffer;
    size_t done = 0;
    while (done < bytes) {
        if (from_stdin) {
            const size_t got = fread(p + done, 1, bytes - done, stdin);
            if (!got) {
                if (ferror(stdin) && errno == EINTR) {
                    clearerr(stdin);
                    continue;
                }
                return false;
            }
            done += got;
        } else {
            const ssize_t got = read(fd, p + done, bytes - done);
            if (got < 0) {
                if (errno == EINTR) continue;
                return false;
            }
            if (!got) return false;
            done += (size_t)got;
        }
    }
    return true;
}

int main(int argc, char **argv)
{
    if (argc > 2 || (argc == 2 && strcmp(argv[1], "-"))) {
        fprintf(stderr, "usage: %s [-] > preview.bgra\n", argv[0]);
        return 1;
    }
    int fd = argc == 1 ? open(HAKIOS_CAMERA_DEVICE, O_RDONLY | O_CLOEXEC) : STDIN_FILENO;
    if (fd < 0) { perror(HAKIOS_CAMERA_DEVICE); return 1; }
    const bool from_stdin = argc != 1;
    struct hakios_camera_frame h;
    bool complete = read_exact(fd, &h, sizeof(h), from_stdin);
    if (!complete || !valid_header(&h)) {
        if (argc == 1) close(fd);
        fputs("Invalid or unavailable RAW10 header\n", stderr);
        return 1;
    }
    // valid_header bounds stride * height to at most 64 MiB, so this cannot overflow.
    const size_t payload = (size_t)h.stride * h.height;
    const size_t size = sizeof(h) + payload;
    struct hakios_camera_frame *frame = malloc(size);
    if (!frame) {
        if (argc == 1) close(fd);
        fprintf(stderr, "Out of memory allocating %zu-byte camera frame\n", size);
        return 1;
    }
    int result = 1;
    *frame = h;
    if (!read_exact(fd, frame + 1, payload, from_stdin)) goto done;
    const unsigned width = h.width / 2, height = h.height / 2;
    size_t bytes = (size_t)width * height * 4;
    uint8_t *pixels = malloc(bytes);
    if (!pixels) {
        fprintf(stderr, "Out of memory allocating %zu-byte preview buffer\n", bytes);
        goto done;
    }
    struct isp isp;
    isp_init(&isp);
    if (marble_preview(&isp, frame, (uint8_t *)(frame + 1), size - sizeof(h), pixels, bytes, width, height) &&
        fwrite(pixels, 1, bytes, stdout) == bytes && !fflush(stdout)) {
        fprintf(stderr, "Camera %u: %ux%u BGRA\n", h.sensor, width, height);
        result = 0;
    }
    free(pixels);
done:
    if (result) fputs("Incomplete, changed or invalid camera frame, or output error\n", stderr);
    free(frame);
    if (argc == 1) close(fd);
    return result;
}
