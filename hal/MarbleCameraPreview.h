#pragma once
#include <string.h>
#include "camera_isp.h"

/* HackiOS camera_isp.c uses fixed 8192-sample scanlines. Validate DMA and
 * destination extents before passing a RAW10 frame to its BGRA renderer. */
static inline bool marble_preview(const struct isp *isp, const struct hakios_camera_frame *frame,
                                  const uint8_t *raw, size_t bytes, uint8_t *bgra, size_t capacity,
                                  uint32_t width, uint32_t height)
{
    if (!isp || !frame || !raw || !bgra || memcmp(frame->magic, HAKIOS_CAMERA_MAGIC, 8) ||
        frame->header_bytes != sizeof(*frame) || frame->bayer > 3 || frame->black >= 1023 ||
        !isp_frame_readable(frame) || !frame->width || !frame->height ||
        (frame->width & 1u) || (frame->height & 1u) || !frame->stride ||
        frame->width > 8192 || frame->height > 8192 ||
        frame->height > bytes / frame->stride || !width || !height || width > 8192 || height > 8192 ||
        height > capacity / (width * 4u))
        return false;
    isp_render_bgra(isp, frame, raw, bgra, width * 4u, width, height, 0, height);
    return true;
}
