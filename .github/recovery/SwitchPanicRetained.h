// SPDX-License-Identifier: BSD-2-Clause-Patent
#ifndef SWITCH_PANIC_RETAINED_H
#define SWITCH_PANIC_RETAINED_H
#include <stdint.h>

#define SWITCH_RETAINED_COPIES 21u
#define SWITCH_RETAINED_STRIDE 0x11000u
#define SWITCH_RETAINED_HEADER 584u
#define SWITCH_RETAINED_TEXT (SWITCH_RETAINED_STRIDE - SWITCH_RETAINED_HEADER)

static inline uint32_t switch_retained_offset(unsigned copy)
{
    return copy < 15u ? copy * SWITCH_RETAINED_STRIDE :
        0x104000u + (copy - 15u) * SWITCH_RETAINED_STRIDE;
}

static inline void switch_retained_vote(void *output, const volatile void *memory, uint32_t bytes)
{
    uint32_t *result = output;
    const volatile uint8_t *base = memory;
    for (uint32_t at = 0; at < (bytes + 3u) / 4u; ++at) {
        uint32_t ones = 0, twos = 0, fours = 0, eights = 0, sixteens = 0;
        for (unsigned copy = 0; copy < SWITCH_RETAINED_COPIES; ++copy) {
            uint32_t value = ((const volatile uint32_t *)(base + switch_retained_offset(copy)))[at];
            uint32_t carry = ones & value;
            ones ^= value;
            value = carry; carry = twos & value; twos ^= value;
            value = carry; carry = fours & value; fours ^= value;
            value = carry; carry = eights & value; eights ^= value;
            sixteens ^= carry;
        }
        result[at] = sixteens | (eights & (fours | (twos & ones)));
    }
}
#endif
