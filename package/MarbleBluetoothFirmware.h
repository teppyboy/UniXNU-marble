/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#ifndef MARBLE_BLUETOOTH_FIRMWARE_H
#define MARBLE_BLUETOOTH_FIRMWARE_H
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
static inline uint32_t marble_bt_le32(const uint8_t *p)
{
    return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}
static inline uint16_t marble_bt_le16(const uint8_t *p)
{
    return (uint16_t)((uint16_t)p[0] | (uint16_t)p[1] << 8);
}
/* Validate Qualcomm TLV patch/NVM structure before handing bytes to btqca. */
static inline bool marble_bt_tlv_valid(const uint8_t *data, size_t size)
{
    if (!data || size < 4) return false;
    const uint32_t type_len = marble_bt_le32(data);
    const unsigned type = type_len & 0xffu;
    const size_t length = type_len >> 8;
    size_t offset = 4, span = 0;
    if (type == 1) {
        /* Patch header: TLV header + tlv_type_patch (24 bytes). */
        if (length != size - 4 || length < 24) return false;
        const uint32_t total_size = marble_bt_le32(data + 4);
        const uint32_t data_length = marble_bt_le32(data + 8);
        const uint8_t download_mode = data[14];
        if (download_mode > 3) return false;
        if (total_size > length || data_length > total_size) return false;
        return true;
    }
    if (type == 2) {
        if (length != size - 4) return false;
        span = length;
    } else if (type == 4) {
        /* Multi-set NVM wrapper: outer TLV header then the first type 2 set. */
        if (length != size - 4 || size < 8) return false;
        const uint32_t inner = marble_bt_le32(data + 4);
        if ((inner & 0xffu) != 2) return false;
        span = inner >> 8;
        offset = 8;
        if (span > size - offset) return false;
    } else {
        return false;
    }
    size_t index = 0;
    const uint8_t *tags = data + offset;
    while (index + 12 <= span) {
        const uint16_t tag_length = marble_bt_le16(tags + index + 2);
        if ((size_t)tag_length > span - index - 12) return false;
        index += 12 + tag_length;
    }
    return index == span;
}
/* stage-bluetooth-firmware.py consumes this exact addon-relative prefix. */
#define MARBLE_BT_FIRMWARE_PREFIX "firmware/qca"
#define MARBLE_BT_FIRMWARE_ROOT "/private/var/ngpu/" MARBLE_BT_FIRMWARE_PREFIX
#ifdef __cplusplus
extern "C" {
#endif
int marble_bt_firmware_read(const char *name, uint8_t **data, size_t *size);
void marble_bt_firmware_release(uint8_t *data, size_t size);
#ifdef __cplusplus
}
#endif
#endif
