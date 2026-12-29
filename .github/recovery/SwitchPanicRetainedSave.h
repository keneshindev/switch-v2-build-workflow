// SPDX-License-Identifier: BSD-2-Clause-Patent
#include "SwitchPanicRetained.h"
_Static_assert(sizeof(struct switch_panic_record) == SWITCH_RETAINED_HEADER, "retained panic ABI");

static void switch_panic_retained_prepare(void)
{
    if (!save_on || !region || record()->magic != RECORD_MAGIC)
        return;
    volatile uint8_t *copy = region;
    const volatile uint8_t *source = (const volatile uint8_t *)record();
    for (uint32_t i = 0; i < SWITCH_RETAINED_STRIDE; ++i)
        copy[i] = 0;
    for (uint32_t i = 0; i < SWITCH_RETAINED_HEADER; ++i)
        copy[i] = source[i];
    volatile struct switch_panic_record *header = (volatile void *)copy;
    const uint32_t length = header->text_bytes < SWITCH_RETAINED_TEXT ?
        header->text_bytes : SWITCH_RETAINED_TEXT;
    for (uint32_t i = 0; i < length; ++i)
        copy[SWITCH_RETAINED_HEADER + i] = console()->text[i];
    if (length != header->text_bytes) {
        header->phase = 3;
        header->text_bytes = length;
        header->text_crc = crc_of(copy + SWITCH_RETAINED_HEADER, length);
        header->blocks = (length + BLOCK_BYTES - 1) / BLOCK_BYTES;
        for (uint32_t b = 0; b < 128; ++b) {
            const uint32_t at = b * BLOCK_BYTES;
            const uint32_t bytes = at < length ?
                (length - at < BLOCK_BYTES ? length - at : BLOCK_BYTES) : 0;
            header->block_crc[b] = bytes ? crc_of(copy + SWITCH_RETAINED_HEADER + at, bytes) : 0;
        }
        header->header_crc = crc_of(header, offsetof(struct switch_panic_record, header_crc));
    }
    shot()->magic = 0;
    for (unsigned n = 1; n < SWITCH_RETAINED_COPIES; ++n) {
        volatile uint8_t *destination = region + switch_retained_offset(n);
        for (uint32_t i = 0; i < SWITCH_RETAINED_STRIDE; ++i)
            destination[i] = copy[i];
    }
    drain();
}
