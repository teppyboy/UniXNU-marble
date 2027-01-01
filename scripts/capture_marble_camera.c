// SPDX-License-Identifier: BSD-2-Clause-Patent
// Read one HackiOS camera frame (or a saved record on stdin), emit half-size BGRA.
#include <fcntl.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
#include "MarbleCameraPreview.h"
#include "MarbleCameraWiring.h"

static bool valid_header(const struct hakios_camera_frame *h)
{
    return !memcmp(h->magic, HAKIOS_CAMERA_MAGIC, 8) && h->header_bytes == sizeof(*h) &&
           h->sensor < sizeof(marble_camera_routes)/sizeof(marble_camera_routes[0]) &&
           h->sequence && h->bayer <= 3 && h->black < 1023 &&
           h->width && h->height && !(h->width & 1u) && !(h->height & 1u) && h->stride &&
           isp_frame_readable(h) && h->width <= 8192 && h->height <= 8192 &&
           (uint64_t)h->stride * h->height <= (64u << 20);
}

static bool read_exact(int fd, void *buffer, size_t bytes, bool from_stdin)
{
    uint8_t *p = (uint8_t *)buffer;
    size_t done = 0;
    while (done < bytes) {
        if (from_stdin) {
            const size_t got = fread(p + done, 1, bytes - done, stdin);
            if (!got) return false;
            done += got;
        } else {
            const ssize_t got = read(fd, p + done, bytes - done);
            if (got <= 0) return false;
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
    int fd = argc == 1 ? open(HAKIOS_CAMERA_DEVICE, O_RDONLY) : STDIN_FILENO;
    if (fd < 0) { perror(HAKIOS_CAMERA_DEVICE); return 1; }
    struct hakios_camera_frame h;
    bool complete = read_exact(fd, &h, sizeof(h), argc != 1);
    if (!complete || !valid_header(&h)) {
        if (argc == 1) close(fd);
        fputs("Invalid or unavailable RAW10 header\n", stderr);
        return 1;
    }
    size_t size = sizeof(h) + (size_t)h.stride * h.height;
    struct hakios_camera_frame *frame = malloc(size);
    if (!frame) { if (argc == 1) close(fd); return 1; }
    int result = 1;
    if (argc == 1) {
        // Every device read starts a new record. A second opener can change modes.
        if (!read_exact(fd, frame, size, false) || !valid_header(frame) ||
            frame->sensor != h.sensor || frame->width != h.width || frame->height != h.height ||
            frame->stride != h.stride || frame->bayer != h.bayer || frame->black != h.black) goto done;
    } else {
        *frame = h;
        if (!read_exact(fd, frame + 1, size - sizeof(h), true)) goto done;
    }
    const unsigned width = h.width / 2, height = h.height / 2;
    size_t bytes = (size_t)width * height * 4;
    uint8_t *pixels = malloc(bytes);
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
