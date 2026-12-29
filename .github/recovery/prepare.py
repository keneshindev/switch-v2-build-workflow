from pathlib import Path
import shutil
import sys

root = Path(sys.argv[1]).resolve()
assets = Path(__file__).resolve().parent


def replace(relative, before, after):
    path = root / relative
    text = path.read_text()
    if text.count(before) != 1:
        raise SystemExit(f'Unexpected recovery input in {relative}: {before[:70]}')
    path.write_text(text.replace(before, after))


usb = 'drivers/SwitchUSB/'
for declaration in (
    'startSetHalt(uint32_t dci, bool halt, DciSettle &state)',
    'startDropQueued(uint32_t dci, DciSettle &state)',
    'advanceSettle(DciSettle &state, bool allowFastPoll)',
):
    replace(usb + 'XudcHardware.h', declaration + ';',
            declaration[:-1] + ', bool reportTimeout = true);')
    replace(usb + 'XudcHardware.cpp', 'Hardware::' + declaration,
            'Hardware::' + declaration[:-1] + ', bool reportTimeout)')
replace(usb + 'XudcHardware.cpp',
        '                IOLog("SwitchUSB: DCI bits %#x: %s reads %#x, not %#x, %u ms after the change\\n", state.wait.mask,',
        '                if (reportTimeout)\n                    IOLog("SwitchUSB: DCI bits %#x: %s reads %#x, not %#x, %u ms after the change\\n", state.wait.mask,')
for start, end in (('startSetHalt', 'halted'), ('startDropQueued', 'push')):
    path = root / usb / 'XudcHardware.cpp'
    text = path.read_text()
    begin = text.index('Hardware::' + start + '(')
    finish = text.index('Hardware::' + end + '(', begin)
    section = text[begin:finish]
    if section.count('return advanceSettle(state, true);') != 1:
        raise SystemExit(f'Unexpected panic settle wrapper {start}')
    path.write_text(text[:begin] + section.replace('return advanceSettle(state, true);',
        'return advanceSettle(state, true, reportTimeout);') + text[finish:])
shutil.copyfile(assets / 'SwitchXUDCPanic.cpp', root / usb / 'SwitchXUDCPanic.cpp')
replace(usb + 'BUILD.bazel', '        "SwitchXUDCEvents.cpp",',
        '        "SwitchXUDCEvents.cpp",\n        "SwitchXUDCPanic.cpp",')
replace(usb + 'BUILD.bazel', '        "kits/SwitchDT",',
        '        "kits/SwitchDT",\n        "kits/SwitchIdle",')
replace(usb + 'SwitchXUDC.h', 'public:\n    bool begin(IOService *provider, char *why, size_t whySize);', '''#if DEVELOPMENT || DEBUG
    thread_call_t recoveryTestCall = nullptr;
    bool recoveryTestRequested = false;
    bool beginRecoveryTests();
    void endRecoveryTests();
    static void recoveryTest(void *, void *);
    bool recoverySetup(const Event &);
#endif
public:
#if DEVELOPMENT || DEBUG
    void panicPoll(const void *, uint32_t, uint32_t);
#endif
    bool begin(IOService *provider, char *why, size_t whySize);''')
replace(usb + 'SwitchXUDC.cpp', 'namespace {\nbool gHostVbus', '''#if DEVELOPMENT || DEBUG
extern void switch_panic_usb_set_controller(SwitchXUDC *);
#endif

namespace {
bool gHostVbus''')
replace(usb + 'SwitchXUDC.cpp', '    running = controller;', '''    running = controller;
#if DEVELOPMENT || DEBUG
    switch_panic_usb_set_controller(controller);
#endif''')
replace(usb + 'SwitchXUDC.cpp', '    if (running == controller)\n        running = nullptr;', '''    if (running == controller) {
        running = nullptr;
#if DEVELOPMENT || DEBUG
        switch_panic_usb_set_controller(nullptr);
#endif
    }''')
replace(usb + 'SwitchXUDC.cpp', '    loop = IOWorkLoop::workLoop();', '''#if DEVELOPMENT || DEBUG
    if (!beginRecoveryTests()) {
        snprintf(why, whySize, "recovery test thread allocation failed");
        return false;
    }
#endif
    loop = IOWorkLoop::workLoop();''')
replace(usb + 'SwitchXUDC.cpp', '    ep0Buffer.release();', '''#if DEVELOPMENT || DEBUG
    endRecoveryTests();
#endif
    ep0Buffer.release();''')
replace(usb + 'SwitchXUDCEvents.cpp', 'void SwitchXUDC::setupEvent(const Event &e)\n{', '''void SwitchXUDC::setupEvent(const Event &e)
{
#if DEVELOPMENT || DEBUG
    if (recoverySetup(e))
        return;
#endif''')
panic = 'diagnostics/switch/SwitchPanicSave.c'
for name in ('SwitchPanicRetained.h', 'SwitchPanicRetainedSave.h'):
    shutil.copyfile(assets / name, root / 'diagnostics/switch' / name)
replace(panic, 'static void format_time(char *out, size_t bytes, uint64_t secs)',
        '#if DEVELOPMENT || DEBUG\n#include "SwitchPanicRetainedSave.h"\n#endif\n\nstatic void format_time(char *out, size_t bytes, uint64_t secs)')
replace(panic, '#define SCREEN_REBOOT_S   60u', '#define SCREEN_REBOOT_S   20u')
replace(panic, '#define WATCHDOG_REBOOT_S 60u', '#define WATCHDOG_REBOOT_S 20u')
replace(panic, 'void switch_panic_logged(void)\n{', '''#if DEVELOPMENT || DEBUG
extern void switch_panic_usb_poll(const void *, uint32_t, uint32_t) __attribute__((weak));
#endif

void switch_panic_logged(void)
{''')
replace(panic, '    if (!save_on || !region || !reboot_s)\n        return;', '''#if DEVELOPMENT || DEBUG
    if (save_on && region && switch_panic_usb_poll)
        switch_panic_usb_poll((const void *)(uintptr_t)region, REGION_BYTES, 15);
    if (save_on && region)
        switch_panic_retained_prepare();
#endif
    if (!save_on || !region || !reboot_s)
        return;''')

# From the newer SwitchPanicSave.c reset fix, scoped to the Iowa recovery build.
replace(panic, '#define PMC_RST_STATUS    (0x400u + 0x1b4u)', '''#define PMC_RST_STATUS    (0x400u + 0x1b4u)
#define PMC_BR_COMMAND_BASE (0x400u + 0x908u)
#define PMC_BR_CMD_HEADER   0x00005152u
#define PMC_BR_CMD_BLOCK0   0x806f033cu
#define PMC_BR_CMD_DATA0    0x99422016u
#define PMC_BR_CMD_DATA1    0x00008041u
#define APB_MISC_PA         UINT64_C(0x70000000)
#define APB_MISC_GP_HIDREV   0x804u
#define CAR_RST_DEV_L_CLR   0x304u
#define CAR_CLK_ENB_L_SET   0x320u
#define CAR_L_TMR           (1u << 5)''')
replace(panic, 'static unsigned save_on, hekate_on, reboot_s;',
        'static unsigned recovery_b01;\nstatic unsigned save_on, hekate_on, reboot_s;')
replace(panic, 'static void arm_watchdog(unsigned seconds)\n{', '''static void disarm_watchdog(void);

static void recovery_bootrom_reset(void)
{
    if (!pmc || !recovery_b01)
        return;
    pmc[PMC_BR_COMMAND_BASE / 4] = 0;
    drain();
    pmc[PMC_BR_COMMAND_BASE / 4 + 1] = PMC_BR_CMD_BLOCK0;
    pmc[PMC_BR_COMMAND_BASE / 4 + 2] = PMC_BR_CMD_DATA0;
    pmc[PMC_BR_COMMAND_BASE / 4 + 3] = PMC_BR_CMD_DATA1;
    drain();
    pmc[PMC_BR_COMMAND_BASE / 4] = PMC_BR_CMD_HEADER;
    drain();
}

static void arm_watchdog(unsigned seconds)
{''')
replace(panic, '    if (!tmr || !seconds)\n        return;', '''    if (!tmr)
        return;
    if (car) {
        car[CAR_CLK_ENB_L_SET / 4] = CAR_L_TMR;
        car[CAR_RST_DEV_L_CLR / 4] = CAR_L_TMR;
        drain();
    }
    disarm_watchdog();
    if (!seconds)
        return;
    recovery_bootrom_reset();''')
replace(panic, 'static void __attribute__((noreturn)) pmc_reset(void)\n{', '''static void __attribute__((noreturn)) pmc_reset(void)
{
    recovery_bootrom_reset();''')
replace(panic, '    car = (volatile uint32_t *)ml_io_map((vm_offset_t)CAR_PA, 4096);', '''    car = (volatile uint32_t *)ml_io_map((vm_offset_t)CAR_PA, 4096);
    const volatile uint32_t *misc = (const volatile uint32_t *)ml_io_map((vm_offset_t)APB_MISC_PA, 4096);
    if (misc) {
        const uint32_t hidrev = misc[APB_MISC_GP_HIDREV / 4];
        recovery_b01 = ((hidrev >> 8) & 0xffu) == 0x21u && ((hidrev >> 4) & 0xfu) >= 2u;
    }
    disarm_watchdog();''')
print('Prepared Radio 3 recovery diagnostics source.')
