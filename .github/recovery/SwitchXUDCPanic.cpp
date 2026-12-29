// SPDX-License-Identifier: BSD-2-Clause-Patent
#include "SwitchXUDC.h"
#include "../../kits/SwitchIdle/switch_idle.h"
#include <pexpert/pexpert.h>
#include <machine/machine_routines.h>

#if DEVELOPMENT || DEBUG
extern "C" uint32_t crc32(uint32_t, const void *, size_t);
extern "C" void switch_panic_save_watchdog(unsigned);
extern "C" int switch_panic_save_ready(void);

namespace {
SwitchXUDC *panicController;

uint64_t counter()
{
    uint64_t value;
    __asm__ volatile("isb; mrs %0, cntvct_el0" : "=r"(value));
    return value;
}

uint64_t frequency()
{
    uint64_t value;
    __asm__ volatile("mrs %0, cntfrq_el0" : "=r"(value));
    return value ? value : 19200000u;
}

struct Snapshot {
    uint32_t magic, version, bytes, chunk;
    uint64_t identifier;
    uint32_t checksum, reserved;
};
static_assert(sizeof(Snapshot) == 32);
}  // namespace

void switch_panic_usb_set_controller(SwitchXUDC *controller)
{
    __atomic_store_n(&panicController, controller, __ATOMIC_RELEASE);
}

bool SwitchXUDC::beginRecoveryTests()
{
    uint32_t enabled = 0;
    if (!PE_parse_boot_argn("switch-recovery-test", &enabled, sizeof(enabled)) || enabled != 1)
        return true;
    recoveryTestCall = thread_call_allocate_with_options(&SwitchXUDC::recoveryTest, this,
        THREAD_CALL_PRIORITY_KERNEL, THREAD_CALL_OPTIONS_ONCE);
    return recoveryTestCall != nullptr;
}

void SwitchXUDC::endRecoveryTests()
{
    if (recoveryTestCall) {
        thread_call_cancel_wait(recoveryTestCall);
        thread_call_free(recoveryTestCall);
        recoveryTestCall = nullptr;
    }
}

void SwitchXUDC::recoveryTest(void *, void *argument)
{
    IOSleep(1000);
    if (reinterpret_cast<uintptr_t>(argument) == 1)
        panic("SwitchRecovery: controlled panic for USB and retained-record test");
    switch_idle_set_c7_paused(true);
    IOSleep(100);
    switch_panic_save_watchdog(8);
    IOLog("SwitchRecovery: watchdog armed, disabling this CPU's interrupts\n");
    (void)ml_set_interrupts_enabled(FALSE);
    for (;;)
        __asm__ volatile("wfi" ::: "memory");
}

bool SwitchXUDC::recoverySetup(const Event &event)
{
    const uint32_t first = event.d[0], second = event.d[1];
    const uint16_t value = first >> 16;
    if (!recoveryTestCall || (first & 0xffffu) != 0xd540u || second != 0x4350u ||
        (value != 1 && value != 2) || stage != Stage::Idle || ep0Count ||
        dciSettles[0].active() || event.setupSequence() >= 0xfffeu || !switch_panic_save_ready())
        return false;
    bool expected = false;
    if (!__atomic_compare_exchange_n(&recoveryTestRequested, &expected, true, false,
                                    __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE))
        return false;
    hw.push(0, 0, 0, trbType(TRB_STATUS) | TRB_IOC | TRB_DIR_IN);
    hw.doorbell(0, event.setupSequence());
    thread_call_enter1(recoveryTestCall, reinterpret_cast<void *>(static_cast<uintptr_t>(value)));
    return true;
}

extern "C" void switch_panic_usb_poll(const void *record, uint32_t bytes, uint32_t seconds)
{
    SwitchXUDC *controller = __atomic_load_n(&panicController, __ATOMIC_ACQUIRE);
    if (controller)
        controller->panicPoll(record, bytes, seconds);
}

void SwitchXUDC::panicPoll(const void *record, uint32_t bytes, uint32_t seconds)
{
    if (!record || !bytes || bytes > 0x200000u || !seconds || seconds > 15u ||
        !onBus || asleep || suspended || hostOwnsPort || stopping || speed == kSpeedNone ||
        __atomic_load_n(&hw.systemError.seen, __ATOMIC_ACQUIRE) || draining || stage != Stage::Idle ||
        ep0Count || dciSettles[0].active() || !ep0Buffer.va || !hw.ringReady(0))
        return;
    const uint64_t deadline = counter() + frequency() * seconds;
    const Snapshot snapshot = {0x31505753u, 1, bytes, kEp0Bytes, counter(), crc32(0, record, bytes), 0};
    enum class Transfer { Idle, Data, Status, Finish };
    Transfer transfer = Transfer::Idle;
    uint32_t pending = 0;
    uint16_t serial = 0;
    const auto settle = [&](SettleStatus status, DciSettle &state) {
        const uint64_t limit = counter() + frequency() / 50u;
        while (status == SettleStatus::Pending && counter() < limit && counter() < deadline)
            status = hw.advanceSettle(state, true, false);
        return status == SettleStatus::Done;
    };
    while (counter() < deadline) {
        (void)hw.takeInterrupt();
        Event event;
        for (uint32_t handled = 0; handled < 2 * kEventSegmentTrbs && counter() < deadline; ++handled) {
            if (!hw.nextEvent(event))
                break;
            if (event.type() == TRB_PORT_EVENT) {
                hw.finishEvents();
                return;
            }
            if (event.type() == TRB_SETUP_EVENT) {
                const uint32_t first = event.d[0], second = event.d[1];
                const uint8_t direction = first, command = first >> 8;
                const uint16_t value = first >> 16, index = second, length = second >> 16;
                serial = event.setupSequence();
                if (serial >= 0xfffeu)
                    return;
                DciSettle state = {};
                if (!settle(hw.startDropQueued(0, state, false), state))
                    return;
                state = {};
                if (!settle(hw.startSetHalt(0, false, state, false), state))
                    return;
                transfer = Transfer::Idle;
                if (index == 0x4350u && direction == 0xc0u && command == 0xd3u && length) {
                    uint32_t count;
                    if (value == 0xffffu) {
                        count = length < sizeof(snapshot) ? length : static_cast<uint32_t>(sizeof(snapshot));
                        memcpy(ep0Buffer.va, &snapshot, count);
                    } else {
                        const uint32_t offset = static_cast<uint32_t>(value) * kEp0Bytes;
                        if (offset >= bytes || length > kEp0Bytes)
                            return;
                        count = length < bytes - offset ? length : bytes - offset;
                        memcpy(ep0Buffer.va, static_cast<const uint8_t *>(record) + offset, count);
                    }
                    switch_dcache_clean(ep0Buffer.va, count);
                    pending = hw.push(0, ep0Buffer.pa, count, trbType(TRB_DATA) | TRB_IOC | TRB_DIR_IN);
                    transfer = Transfer::Data;
                    hw.doorbell(0, serial);
                } else if (index == 0x4350u && direction == 0x40u && command == 0xd4u && !length && !value) {
                    pending = hw.push(0, 0, 0, trbType(TRB_STATUS) | TRB_IOC | TRB_DIR_IN);
                    transfer = Transfer::Finish;
                    hw.doorbell(0, serial);
                } else {
                    state = {};
                    if (!settle(hw.startSetHalt(0, true, state, false), state))
                        return;
                }
            } else if (event.type() == TRB_TRANSFER_EVENT && event.dci() == 0 &&
                       event.trb() == pending && transfer != Transfer::Idle) {
                if (event.code() != COMP_SUCCESS && event.code() != COMP_SHORT_PACKET)
                    return;
                if (transfer == Transfer::Finish) {
                    hw.finishEvents();
                    return;
                }
                if (transfer == Transfer::Data) {
                    pending = hw.push(0, 0, 0, trbType(TRB_STATUS) | TRB_IOC);
                    transfer = Transfer::Status;
                    hw.doorbell(0, serial);
                } else {
                    transfer = Transfer::Idle;
                }
            }
        }
        hw.finishEvents();
        __asm__ volatile("yield" ::: "memory");
    }
}
#endif
