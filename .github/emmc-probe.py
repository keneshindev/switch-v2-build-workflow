"""Prepare a diagnostic-only source tree for one inherited eMMC sector read."""

import argparse
import json
from pathlib import Path


def replace(path, original, replacement):
    contents = path.read_text()
    if contents.count(original) != 1:
        raise SystemExit(f'Unexpected source in {path}: {original[:80]}')
    path.write_text(contents.replace(original, replacement))


def main(source, root_driver, verbose_console, multiblock, warm_reset_trace, flight_recorder, emmc_timing,
         emmc_dma_reads, development_bootstrap, shutdown_trace):
    if shutdown_trace:
        radio_trace(source)
    boot = source / 'boot/u-boot-script.txt'
    text = boot.read_text()
    start = text.index('        # The SD reference')
    end = text.index('        if test "${handoff_status}" = "READY"; then', start)
    boot.write_text(text[:start] + '''        setenv stdout vidconsole
        setenv stderr vidconsole
        echoe "eMMC probe: select the eMMC user area"
        if mmc dev 0 0 && read mmc 0 0xA001F200 1 1; then
            if itest.l *0xA001F200 == 0x20494645 && itest.l *0xA001F204 == 0x54524150; then
                echoe "eMMC probe: firmware read GPT, starting XNU"
            else
                setenv handoff_status EMMC_GPT_SIGNATURE_FAILED
            fi
        else
            setenv handoff_status EMMC_FIRMWARE_READ_FAILED
        fi
''' + text[end:])
    loader = source / 'boot/loader/loader.c'
    text = loader.read_text()
    if text.count('#if LOAD_SD_REFERENCE\n') != 3:
        raise SystemExit('Unexpected SD reference checks in the loader')
    loader.write_text(text.replace('#if LOAD_SD_REFERENCE\n', '#if 0 /* eMMC probe build has no SD handoff */\n'))
    if verbose_console:
        replace(loader, '#if SWITCH_VERBOSE_CONSOLE\n',
                '''        /* This diagnostic entry always starts XNU's text console. */
        static const char console_args[] = "-v";
        if (!verbose && switch_boot_args_append(
                (volatile char *)(uintptr_t)(LOAD_ARGS + SWITCH_BOOT_ARGS_COMMAND_LINE),
                console_args, sizeof(console_args), &verbose) != SWITCH_BOOT_ARGS_OK)
            refuse(0x760 + SWITCH_BOOT_ARGS_TOO_LONG);
''')
        replace(loader, '''#else
        (void)verbose;
#endif
    }
#if LOAD_FULL_RAM''',
                '''    }
#if LOAD_FULL_RAM''')

    driver = source / 'drivers/NativeSwitchBlock/NativeSwitchBlock.cpp'
    if root_driver:
        enable_root_driver(driver, multiblock, verbose_console, emmc_timing, emmc_dma_reads)
        enable_root_trace(source, verbose_console)
        enable_composited_video_test(source)
        enable_firmware_restart_test(source)
        if warm_reset_trace:
            enable_warm_reset_trace(source)
        if flight_recorder:
            enable_boot_recordings(source)
        if shutdown_trace:
            enable_shutdown_breadcrumbs(source)
        if flight_recorder or shutdown_trace:
            package_debug_kernel_with_release_userspace(source)
    else:
        install_probe(driver)
    if development_bootstrap:
        enable_development_bootstrap(source)
    replace(source / 'boot/defs.bzl', '            boot_script = depset([script_text]),',
            '            boot_script = depset([script_text]),\n'
            '            emmc_probe = depset([bl33]),')


def enable_composited_video_test(source):
    """Keep backboardd's existing composited fallback when requested at boot."""
    display = source / 'drivers/NativeMobileDisplay/NativeLegacyDisplay.cpp'
    replace(display, '''extern "C" bool native_legacy_detach_ready(void)
{
''', '''extern "C" bool native_legacy_detach_ready(void)
{
    uint32_t composited = 0;
    if (PE_parse_boot_argn("switch-no-detached-layers", &composited, sizeof(composited)) && composited) {
        IOLog("SwitchDisplay: detached layers disabled by boot argument\\n");
        return false;
    }
''')


def enable_firmware_restart_test(source):
    """Try the Switchroot firmware reset before the existing PMIC restart."""
    power = source / 'drivers/SwitchPower/SwitchPMIC.cpp'
    replace(power, '''    const int err = pmicSoftReset(restart);
''', '''    uint32_t firmwareRestart = 0;
    if (restart && PE_parse_boot_argn("switch-firmware-restart", &firmwareRestart, sizeof(firmwareRestart)) &&
        firmwareRestart) {
        IOLog("SwitchPMIC: requesting PSCI restart after clean shutdown\\n");
        psciSystemReset();
        IOLog("SwitchPMIC: PSCI restart returned; falling back to PMIC restart\\n");
    }
    const int err = pmicSoftReset(restart);
''')


def enable_development_bootstrap(source):
    """Include the upstream SSH packages in a release-kernel boot package."""
    replace(source / 'bootstrap/BUILD.bazel', '''    development = select({
        "//bazel:release": None,
        "//conditions:default": ":development",
    }),''', '    development = ":development",')
    replace(source / 'boot/BUILD.bazel', '''    }) | select({
        ":local_debug": BOOTSTRAP_DEVELOPMENT_PACKAGES,
        "//conditions:default": {},
    }) | select({''', '''    }) | BOOTSTRAP_DEVELOPMENT_PACKAGES | select({''')
    manifest = source / 'overlay/manifest.json'
    overlay = json.loads(manifest.read_text())
    packages = {'openssh-client', 'openssh-sftp-server', 'openssh-server', 'switch-ssh', 'top'}
    paths = {f'/usr/share/Switch/bootstrap/packages/{name}.deb' for name in packages}
    entries = [entry for entry in overlay['files'] if entry.get('path') in paths]
    if len(entries) != len(paths) or not all(entry.get('debug') is True for entry in entries):
        raise SystemExit('Unexpected development bootstrap overlay entries')
    for entry in entries:
        del entry['debug']
    manifest.write_text(json.dumps(overlay, indent=2) + '\n')
    assembly = source / 'bootstrap/assemble.py'
    replace(assembly, """    packages.add_file(control, 'control', metadata(text, {'Version': version + '+switch4'}))
    files = {}""", """    packages.add_file(control, 'control', metadata(text, {'Version': version + '+switch5'}))
    # The migration registers apps after package installation. Running uicache
    # again here can abort the transaction before it loads the development jobs.
    postinstall = control['postinst'][1].decode()
    command = 'uicache -a'
    if postinstall.count(command) != 1:
        raise ValueError('Unexpected uikittools post-install trigger')
    postinstall = postinstall.replace(
        command, 'if [ "${SWITCH_BOOTSTRAP_UPDATE:-0}" != 1 ]; then uicache -a; fi'
    )
    packages.add_file(control, 'postinst', postinstall.encode(), 0o755)
    files = {}""")


def instrument_thermal_shutdown(source):
    """Bound only the final sensor drain. Leave runtime, sleep and teardown waits intact."""
    path = source / 'drivers/SwitchPower/SwitchThermal.cpp'
    text = path.read_text()
    start = text.index('void SwitchThermal::shutdown()\n{')
    end = text.index('void SwitchThermal::suspend()', start)
    body = text[start:end]
    if body.count('    loop->runAction(') != 2 or body.count('    drainTmpI2c();') != 1:
        raise SystemExit('Unexpected thermal shutdown')
    body = body.replace('    loop->runAction(', '    thermalMark(0x79);\n    loop->runAction(', 1)
    body = body.replace('    drainTmpI2c();', '''    thermalMark(0x7a);
    // The sensor callback can stop arriving during shutdown. Keep its lock,
    // in-flight flag and owner alive for a late completion.
    bool waiting = false;
    if (i2cDrainLock) {
        uint64_t until = 0;
        clock_interval_to_deadline(500, kMillisecondScale, &until);
        IOLockLock(i2cDrainLock);
        while (i2cInFlight) {
            if (IOLockSleepDeadline(i2cDrainLock, &i2cInFlight, until, THREAD_UNINT) != THREAD_AWAKENED)
                break;
        }
        waiting = i2cInFlight;
        IOLockUnlock(i2cDrainLock);
    }
    if (waiting)
        IOLog("SwitchThermal: sensor request still pending at shutdown deadline\\n");
    thermalMark(waiting ? 0x7f : 0x7b);''')
    body = body.replace('    if (perfLock) {', '    thermalMark(0x7c);\n    if (perfLock) {')
    body = body.replace('    }\n    loop->runAction(', '    }\n    thermalMark(0x7d);\n    loop->runAction(')
    if body.count('thermalMark(') != 5:
        raise SystemExit('Unexpected thermal checkpoints')
    path.write_text(text[:start] + '''#if DEVELOPMENT || DEBUG
extern "C" void switch_sleep_mark(unsigned step);
#endif
static void thermalMark(unsigned code)
{
#if DEVELOPMENT || DEBUG
    switch_sleep_mark(code);
#else
    (void)code;
#endif
}

''' + body + text[end:])
    replace(path, '        thermal->shutdown();\n}', '        thermal->shutdown();\n    thermalMark(0x7e);\n}')


def early_cpu_handoff(source):
    """Restore the boot clock before host_reboot shuts down scheduler services."""
    reboot = source / 'kernel/xnu-10063.141.1/bsd/kern/kern_shutdown.c'
    replace(reboot, '#include <switch/shutdown.h>', '''#include <switch/shutdown.h>
extern void switch_thermal_cpu_quiesce(void);''')
    replace(reboot, '\thost_reboot(host_priv_self(), hostboot_option);',
            '''	/* Only the final shutdown owner reaches here. Leave quick and panic paths alone. */
	if (!(howto & (RB_QUICK | RB_PANIC | RB_NOSYNC))) {
		switch_thermal_cpu_quiesce();
	}
	host_reboot(host_priv_self(), hostboot_option);''')

    path = source / 'drivers/SwitchPower/SwitchThermal.cpp'
    replace(path, 'void SwitchThermal::quiesceCpu()\n{', '''static void thermalMark(unsigned code);

void SwitchThermal::quiesceCpu()
{
    thermalMark(0x01);''')
    replace(path, '''    IOLockLock(perfLock);
    if (__atomic_load_n(&perfRaised, __ATOMIC_ACQUIRE) && dfllMode)
        restoreCpu("shutting down", CpuDown::ForGood);
    IOLockUnlock(perfLock);''', '''    thermalMark(0x02);
    IOLockLock(perfLock);
    if (dfllMode) {
        // The worker rechecks perfPending under this lock. No new raise after this point,
        // even if a thermal trip already moved the CPU off the DFLL.
        __atomic_store_n(&perfSettled, true, __ATOMIC_RELEASE);
        if (__atomic_load_n(&perfRaised, __ATOMIC_ACQUIRE))
            restoreCpu("shutting down", CpuDown::ForGood);
    }
    IOLockUnlock(perfLock);
    thermalMark(0x07);''')
    replace(path, '''    __atomic_store_n(&perfRaised, false, __ATOMIC_RELEASE);
    if (down == CpuDown::ForGood)
        perfSettled = true;''', '''    const bool traceHandoff = dfllMode && down == CpuDown::ForGood;
    if (!traceHandoff)
        __atomic_store_n(&perfRaised, false, __ATOMIC_RELEASE);
    if (down == CpuDown::ForGood)
        __atomic_store_n(&perfSettled, true, __ATOMIC_RELEASE);
    if (traceHandoff)
        thermalMark(0x03);''')
    replace(path, '''    syncGovLoop();
    if (dfllMode) {''', '''    if (traceHandoff)
        thermalMark(0x04);
    syncGovLoop();
    if (dfllMode) {
        if (traceHandoff)
            thermalMark(0x05);''')
    replace(path, '''        const int err = tegra_dfll_cpu_disable_to_pllx(because, sizeof(because));''',
            '''        const int err = tegra_dfll_cpu_disable_to_pllx(because, sizeof(because));
        // Keep the late shutdown retry if the hardware never left the DFLL.
        if (traceHandoff && (!err || readCpu(car).source != kSourceDfll))
            __atomic_store_n(&perfRaised, false, __ATOMIC_RELEASE);
        if (traceHandoff)
            thermalMark(0x06);''')


def enable_shutdown_breadcrumbs(source):
    """Record which shared shutdown hook was about to run in the RTC trail."""
    instrument_thermal_shutdown(source)
    early_cpu_handoff(source)
    devices = source / 'drivers/SwitchSuspend/SwitchSleepDevices.cpp'
    text = devices.read_text()
    start = text.index('extern "C" bool switch_shutdown_devices(bool restart)')
    shutdown = text[start:]
    hooks = {
        'switch_shutdown_paging_off();': 0x70,
        'const bool alreadyDark = switch_backlight_shutdown();': 0x71,
        'dark = tegra_panel_shutdown_off() == 0;': 0x72,
        '(void)native_legacy_display_set_scanout(false);': 0x73,
        'switch_usb_shutdown();': 0x74,
        'tegra_nvdec_suspend();': 0x75,
        'switch_thermal_shutdown();': 0x76,
        'switch_block_shutdown();': 0x77,
    }
    for hook, code in hooks.items():
        indent = '        ' if code in (0x72, 0x73) else '    '
        line = indent + hook + '\n'
        if shutdown.count(line) != 1:
            raise SystemExit(f'Unexpected shutdown hook: {hook}')
        shutdown = shutdown.replace(line, f'{indent}switch_sleep_mark({code:#04x});\n' + line)
    devices.write_text(text[:start] + shutdown)
    trail = source / 'diagnostics/switch/SwitchPowerTrail.c'
    replace(trail, '    if ((code & 0x70u) == SWITCH_MARK_HALT_BEGAN)\n',
            '''    static const char *const clock_steps[] = {
        "cancel performance worker", "take performance lock", "stop governor",
        "drain governor loop", "leave DFLL", "publish restored rate", "CPU quiesce returned",
    };
    if (code && code <= sizeof(clock_steps) / sizeof(clock_steps[0]))
        return clock_steps[code - 1];
    static const char *const shutdown_steps[] = {
        "disable paging", "shut down backlight", "power off panel", "stop scanout",
        "shut down USB", "suspend video decoder", "shut down thermal driver",
        "shut down storage driver", "request PSCI reset",
        "stop thermal events", "drain sensor request", "cancel perf call",
        "restore CPU clock", "disable fan drive", "thermal shutdown returned",
        "cancel perf call after sensor timeout",
    };
    if (code >= 0x70u && code < 0x70u + sizeof(shutdown_steps) / sizeof(shutdown_steps[0]))
        return shutdown_steps[code - 0x70u];
    if ((code & 0x70u) == SWITCH_MARK_HALT_BEGAN)
''')
    power = source / 'drivers/SwitchPower/SwitchPMIC.cpp'
    replace(power, '        psciSystemReset();\n        IOLog("SwitchPMIC: PSCI restart returned;',
            '''        if (preemption_enabled()) {
            switch_power_trail_mark(0x78);
            switch_power_trail_mark_flush();
        }
        psciSystemReset();
        if (preemption_enabled()) {
            switch_power_trail_mark(SWITCH_MARK_HALT_PMIC);
            switch_power_trail_mark_flush();
        }
        IOLog("SwitchPMIC: PSCI restart returned;''')


def package_debug_kernel_with_release_userspace(source):
    package = source / 'boot/defs.bzl'
    marker = '# Xcode\'s tools: macOS only, here or on a Mac remote worker with the same Xcode'
    replace(package, marker, '''# Only the kernel changes profile. Keep the userspace artifacts and trust inputs
# in the release configuration used to install the eMMC image.
def _recorder_kernel_config(_settings, _attr):
    return {
        "//bazel:profile": "debug",
        "//command_line_option:compilation_mode": "fastbuild",
    }

_recorder_kernel = transition(
    implementation = _recorder_kernel_config,
    inputs = [],
    outputs = ["//bazel:profile", "//command_line_option:compilation_mode"],
)

''' + marker)
    replace(package, '        "kernel": attr.label(mandatory = True, allow_single_file = True),',
            '''        "kernel": attr.label(mandatory = True, allow_single_file = True, cfg = _recorder_kernel),
        "_allowlist_function_transition": attr.label(
            default = "@bazel_tools//tools/allowlists/function_transition_allowlist",
        ),''')


def enable_boot_recordings(source):
    legacy_display = source / 'drivers/NativeMobileDisplay/NativeLegacyDisplay.cpp'
    replace(legacy_display, '\n// A dump stops every CPU and writes 16 MiB or more: only a gross miss earns one.\n'
            'constexpr uint32_t kRecorderLatePeriods = 6;\n', '\n')
    replace(legacy_display, '#if SWITCH_RECORDER\n            if (judged.slow && periods >= kRecorderLatePeriods',
            '#if SWITCH_RECORDER\n'
            '            // Only a gross miss earns a capture, which pauses every CPU.\n'
            '            constexpr uint32_t kRecorderLatePeriods = 6;\n'
            '            if (judged.slow && periods >= kRecorderLatePeriods')
    store = source / 'kernel/switch/recorder/store.c'
    replace(store, '    const int iopol = proc_get_thread_policy(current_thread(), TASK_POLICY_INTERNAL, TASK_POLICY_IOPOL);',
            '''    thread_t thread = current_thread();
    const int io_tier = proc_get_thread_policy(thread, TASK_POLICY_INTERNAL, TASK_POLICY_IO);
    const int io_passive = proc_get_thread_policy(thread, TASK_POLICY_INTERNAL, TASK_POLICY_PASSIVE_IO);''')
    replace(store, '    proc_set_thread_policy(current_thread(), TASK_POLICY_INTERNAL, TASK_POLICY_IOPOL, IOPOL_THROTTLE);',
            '    proc_set_thread_policy(thread, TASK_POLICY_INTERNAL, TASK_POLICY_IOPOL, IOPOL_THROTTLE);')
    replace(store, '    proc_set_thread_policy(current_thread(), TASK_POLICY_INTERNAL, TASK_POLICY_IOPOL, iopol);',
            '''    // IOPOL_DEFAULT from the getter is not accepted by proc_iopol_to_tier().
    proc_set_thread_policy(thread, TASK_POLICY_INTERNAL, TASK_POLICY_IO, io_tier);
    proc_set_thread_policy(thread, TASK_POLICY_INTERNAL, TASK_POLICY_PASSIVE_IO, io_passive);''')
    recorder = source / 'kernel/switch/recorder/recorder.c'
    replace(recorder, 'void switch_recorder_start(void)\n', '''static void switch_recorder_boot_mark(void *delay, __unused void *unused)
{
    (void)switch_recorder_trigger(SWITCH_RECORDER_MARK, 0, (uintptr_t)delay);
}

void switch_recorder_start(void)
''')
    replace(recorder, '    os_atomic_store(&switch_recorder.call, call, release);\n', '''    os_atomic_store(&switch_recorder.call, call, release);
    /* The watchdog has panicked at about 250 s. Give the recorder time to finish both writes. */
    const uint32_t delays[] = { 95, 170 };
    for (unsigned i = 0; i < sizeof(delays) / sizeof(delays[0]); i++) {
        uint64_t deadline;
        clock_interval_to_deadline(delays[i], NSEC_PER_SEC, &deadline);
        thread_call_func_delayed(switch_recorder_boot_mark, (void *)(uintptr_t)delays[i], deadline);
    }
''')


def install_probe(driver):
    replace(driver, 'bool NativeSwitchBlock::setup()\n{',
            r'''// Diagnostic-only. Firmware selected the eMMC user area and left SDMMC4 running.
[[noreturn]] static void probeEmmcGpt()
{
    constexpr uint64_t controllerPage = 0x700b0000;
    constexpr uint32_t blockSize = 0x04, blockCount = 0x06, argument = 0x08;
    constexpr uint32_t transfer = 0x0c, command = 0x0e, response = 0x10;
    constexpr uint32_t buffer = 0x20, present = 0x24, clock = 0x2c;
    constexpr uint32_t status = 0x30, statusEnable = 0x34, signalEnable = 0x38;
    constexpr uint32_t commandComplete = 1, transferComplete = 2, readReady = 1u << 5;
    constexpr uint32_t error = 1u << 15;
    auto *page = switch_mmio_map(controllerPage, 0x1000);
    if (!page)
        panic("eMMC probe: SDMMC4 mapping failed");
    auto *host = page + 0x600;
    if (!(switch_mmio_read16(host, clock) & 4))
        panic("eMMC probe: SDMMC4 clock unavailable");
    if (!switch_mmio_wait32(host, present, 3, 0, 100000))
        panic("eMMC probe: controller busy before read");
    switch_mmio_write32(host, signalEnable, 0);
    switch_mmio_write32(host, status, 0xffffffff);
    switch_mmio_write32(host, statusEnable, 0xffff0000 | error | readReady | transferComplete | commandComplete);
    switch_mmio_write16(host, blockSize, 512);
    switch_mmio_write16(host, blockCount, 1);
    switch_mmio_write32(host, argument, 1);
    switch_mmio_write16(host, transfer, 1u << 4); // one PIO read
    switch_mmio_write16(host, command, (17u << 8) | 0x3a); // CMD17, R1, data present
    if (!switch_mmio_wait32(host, status, commandComplete, commandComplete, 100000))
        panic("eMMC probe: CMD17 incomplete, status %#x", switch_mmio_read32(host, status));
    const uint32_t r1 = switch_mmio_read32(host, response);
    if ((r1 & 0xfdffe008) || !switch_mmio_wait32(host, status, readReady, readReady, 100000))
        panic("eMMC probe: no read data, R1 %#x status %#x", r1, switch_mmio_read32(host, status));
    switch_mmio_write32(host, status, readReady);
    uint32_t header[128];
    for (unsigned i = 0; i < 128; ++i)
        header[i] = switch_mmio_read32(host, buffer);
    if (!switch_mmio_wait32(host, status, transferComplete, transferComplete, 100000) ||
        (switch_mmio_read32(host, status) & error))
        panic("eMMC probe: PIO transfer incomplete, status %#x", switch_mmio_read32(host, status));
    if (header[0] != 0x20494645 || header[1] != 0x54524150 || header[6] != 1 || header[7] != 0)
        panic("eMMC probe: sector read completed but GPT signature or LBA was wrong");
    const uint32_t size = header[3];
    if (size < 92 || size > sizeof(header))
        panic("eMMC probe: GPT header size %u is invalid", size);
    const uint32_t expected = header[4];
    header[4] = 0;
    uint32_t crc = 0xffffffff;
    const auto *bytes = reinterpret_cast<const uint8_t *>(header);
    for (uint32_t i = 0; i < size; ++i) {
        crc ^= bytes[i];
        for (unsigned bit = 0; bit < 8; ++bit)
            crc = (crc >> 1) ^ (0xedb88320u & (0u - (crc & 1u)));
    }
    if (~crc != expected)
        panic("eMMC probe: GPT CRC mismatch");
    panic("eMMC probe PASS: XNU read eMMC LBA 1 and verified GPT header CRC");
}

bool NativeSwitchBlock::setup()
{
    probeEmmcGpt();''')


def enable_root_driver(driver, multiblock, verbose_console, emmc_timing, emmc_dma_reads):
    code = Path(__file__).with_name('emmc-root.inc').read_text()
    anchor = 'class NativeSwitchBlock;'
    flags = f'#define SWITCH_EMMC_MULTIBLOCK {int(multiblock)}\n'
    flags += f'#define SWITCH_EMMC_TRACE_IO {int(verbose_console)}\n'
    flags += f'#define SWITCH_EMMC_TIMING {int(emmc_timing)}\n'
    flags += f'#define SWITCH_EMMC_DMA_READS {int(emmc_dma_reads)}\n'
    replace(driver, anchor, flags + code + '\n' + anchor)
    anchor = '    void publishFiles();\n'
    replace(driver, anchor, '''    SwitchEmmcRoot emmc;
    IOLock *emmcLock = nullptr;
    uint8_t *emmcBuffer = nullptr;
    EmmcRequest *emmcHead = nullptr, *emmcTail = nullptr;
    EmmcRequest *emmcDone = nullptr, *emmcDoneTail = nullptr;
    uint64_t emmcSubmitted = 0, emmcFinished = 0;
    unsigned emmcSyncWaiters = 0;
#if SWITCH_EMMC_TRACE_IO
    uint64_t emmcCallbacksReturned = 0;
    uint64_t emmcPriorityReads = 0;
    uint64_t emmcMergedReads = 0;
    uint64_t emmcTransferStarted = 0, emmcTransferLba = 0;
    uint64_t emmcCallbackStarted = 0;
    static void emmcTraceWorker(void *, wait_result_t);
#endif
    bool emmcStopping = false;
    static void emmcWorker(void *, wait_result_t);
    static void emmcCompletionWorker(void *, wait_result_t);
    IOReturn emmcTransfer(IOMemoryDescriptor *, uint64_t, uint64_t, bool, uint8_t, IOStorageCompletion *);
    IOReturn emmcSync();
    bool setupSd();
''' + anchor)
    anchor = '    const uint8_t klass = switchSdClassOf(static_cast<uint8_t>(priority >> 6), replay);\n'
    replace(driver, anchor, anchor + '''    if (owner->emmcLock)
        return owner->emmcTransfer(buffer, window->first + block, count, direction == kIODirectionOut, klass,
                                   completion);
''')
    anchor = '    return owner->synchronize(window);'
    text = driver.read_text()
    if text.count(anchor) != 2:
        raise SystemExit('Unexpected synchronize entry points')
    driver.write_text(text.replace(anchor, '''    if (owner->emmcLock)
        return owner->emmcSync();
''' + anchor))
    anchor = 'bool NativeSwitchBlock::setup()\n{'
    replace(driver, anchor, r'''IOReturn NativeSwitchBlock::emmcTransfer(IOMemoryDescriptor *buffer, uint64_t lba, uint64_t count,
                                         bool write, uint8_t klass, IOStorageCompletion *completion)
{
    if (!emmc.window.contains(lba, count))
        return kIOReturnBadArgument;
    auto *request = static_cast<EmmcRequest *>(IOMalloc(sizeof(EmmcRequest)));
    if (!request)
        return kIOReturnNoMemory;
    *request = {nullptr, buffer, lba, count, switch_now_ns(), write, klass, 0, *completion, kIOReturnSuccess, 0};
    IOLockLock(emmcLock);
    if (emmcStopping) {
        IOLockUnlock(emmcLock);
        IOFree(request, sizeof(*request));
        return kIOReturnNotReady;
    }
    buffer->retain();
    emmcEnqueue(emmcHead, emmcTail, request);
    ++emmcSubmitted;
    IOLockWakeup(emmcLock, &emmcHead, true);
    IOLockUnlock(emmcLock);
    return kIOReturnSuccess;
}

void NativeSwitchBlock::emmcWorker(void *context, wait_result_t)
{
    auto *self = static_cast<NativeSwitchBlock *>(context);
    auto *bytes = self->emmcBuffer;
    bool first = true;
    uint64_t readSectors = 0, writtenSectors = 0;
    uint64_t displayDeadline = 0;
    for (;;) {
        IOLockLock(self->emmcLock);
        while (!self->emmcHead)
            IOLockSleep(self->emmcLock, &self->emmcHead, THREAD_UNINT);
        auto *oldest = self->emmcHead;
        const bool allowPriority = kEmmcReadBatch > 1 && !self->emmcSyncWaiters;
        auto *request = emmcPick(self->emmcHead, self->emmcTail, allowPriority);
        uint16_t readBlocks = 0;
        if (kEmmcReadBatch > 1 && !request->write) {
            readBlocks = allowPriority && request == oldest ?
                emmcTakeReadRun(request, self->emmcHead, self->emmcTail) : static_cast<uint16_t>(request->count);
        }
#if SWITCH_EMMC_TIMING
        const uint64_t selectedNs = switch_now_ns();
#endif
#if SWITCH_EMMC_TRACE_IO
        self->emmcPriorityReads += request != oldest;
        self->emmcTransferStarted = switch_now_ns();
        self->emmcTransferLba = request->lba;
#endif
        IOLockUnlock(self->emmcLock);
        if (readBlocks) {
            const bool ok = self->emmc.transfer(request->lba, readBlocks, false, bytes);
            uint64_t offset = 0;
            for (auto *read = request; read; read = read->next) {
                const size_t length = read->count * kSector;
                if (ok && read->buffer->writeBytes(0, bytes + offset, length) == length) {
                    read->done = read->count;
                    readSectors += read->done;
                } else {
                    read->status = kIOReturnIOError;
                }
                offset += length;
            }
        }
        while (!readBlocks && request->done < request->count) {
            const uint64_t offset = request->done * kSector;
            const uint64_t remaining = request->count - request->done;
            const uint16_t blocks = remaining < kEmmcWriteBatch ? static_cast<uint16_t>(remaining) : kEmmcWriteBatch;
            const uint32_t length = blocks * kSector;
            auto *buffer = request->buffer;
            if ((request->write && buffer->readBytes(offset, bytes, length) != length) ||
                !self->emmc.transfer(request->lba + request->done, blocks, request->write, bytes) ||
                (!request->write && buffer->writeBytes(offset, bytes, length) != length)) {
                request->status = kIOReturnIOError;
                break;
            }
            request->done += blocks;
        }
#if SWITCH_EMMC_TIMING
        const uint64_t servicedNs = switch_now_ns();
#endif
        if (first) {
            switch_emmc_boot_marker(2, request->status == kIOReturnSuccess ?
                                    "XNU EMMC FIRST REQUEST COMPLETE" : "XNU EMMC FIRST REQUEST FAILED");
            first = false;
        }
        if (self->emmc.failed)
            panic("eMMC: %s at LBA %llu failed, host status %#x response %#x",
                  request->write ? "write" : "read", request->lba + request->done,
                  switch_mmio_read32(self->emmc.host, 0x30), switch_mmio_read32(self->emmc.host, 0x10));
        if (request->write)
            writtenSectors += request->done;
        else if (!readBlocks)
            readSectors += request->done;
        if (mach_absolute_time() >= displayDeadline) {
            char counts[88];
            snprintf(counts, sizeof(counts), "eMMC sectors read %llu written %llu", readSectors, writtenSectors);
            switch_emmc_boot_marker(8, counts);
            clock_interval_to_deadline(5000, kMillisecondScale, &displayDeadline);
        }
        IOLockLock(self->emmcLock);
#if SWITCH_EMMC_TRACE_IO
        self->emmcTransferStarted = 0;
#endif
        for (auto *completed = request; completed;) {
            auto *next = completed->next;
#if SWITCH_EMMC_TIMING
            completed->selectedNs = selectedNs;
            completed->servicedNs = servicedNs;
#endif
#if SWITCH_EMMC_TRACE_IO
            self->emmcMergedReads += completed != request;
#endif
            ++self->emmcFinished;
            emmcEnqueue(self->emmcDone, self->emmcDoneTail, completed);
            completed = next;
        }
        IOLockWakeup(self->emmcLock, &self->emmcFinished, false);
        IOLockWakeup(self->emmcLock, &self->emmcDone, true);
        IOLockUnlock(self->emmcLock);
    }
}

void NativeSwitchBlock::emmcCompletionWorker(void *context, wait_result_t)
{
    auto *self = static_cast<NativeSwitchBlock *>(context);
    bool first = true;
    for (;;) {
        IOLockLock(self->emmcLock);
        while (!self->emmcDone)
            IOLockSleep(self->emmcLock, &self->emmcDone, THREAD_UNINT);
        auto *request = emmcDequeue(self->emmcDone, self->emmcDoneTail);
#if SWITCH_EMMC_TRACE_IO
        self->emmcCallbackStarted = switch_now_ns();
#endif
        IOLockUnlock(self->emmcLock);
        const IOStorageCompletion completion = request->completion;
        if (first)
            switch_emmc_boot_marker(9, "XNU EMMC FIRST CALLBACK ENTER");
#if SWITCH_EMMC_TIMING
        const uint64_t callbackNs = switch_now_ns();
#endif
        if (completion.action)
            completion.action(completion.target, completion.parameter, request->status, request->done * kSector);
#if SWITCH_EMMC_TIMING
        const uint64_t endNs = switch_now_ns();
        KDBG(request->write ? kEmmcWriteRequestKdbg : kEmmcReadRequestKdbg,
             (request->selectedNs - request->queuedNs) / 1000,
             (request->servicedNs - request->selectedNs) / 1000,
             (callbackNs - request->servicedNs) / 1000, (endNs - callbackNs) / 1000);
#endif
        if (first) {
            switch_emmc_boot_marker(9, "XNU EMMC FIRST CALLBACK RETURN");
            first = false;
        }
#if SWITCH_EMMC_TRACE_IO
        IOLockLock(self->emmcLock);
        self->emmcCallbackStarted = 0;
        ++self->emmcCallbacksReturned;
        IOLockUnlock(self->emmcLock);
#endif
        request->buffer->release();
        IOFree(request, sizeof(*request));
    }
}

#if SWITCH_EMMC_TRACE_IO
static char emmcTraceSample[2][224];
static unsigned emmcTraceSlot;

extern "C" const char *switch_emmc_trace_last(void)
{
    return emmcTraceSample[__atomic_load_n(&emmcTraceSlot, __ATOMIC_ACQUIRE)];
}

void NativeSwitchBlock::emmcTraceWorker(void *context, wait_result_t)
{
    auto *self = static_cast<NativeSwitchBlock *>(context);
    constexpr uint64_t nsPerMs = 1000000;
    uint64_t previousFinished = 0, previousCallbacks = 0;
    unsigned samples = 0;
    for (;;) {
        IOSleep(5000);
        ++samples;
        IOLockLock(self->emmcLock);
        const uint64_t now = switch_now_ns();
        const uint64_t pendingIo = self->emmcSubmitted - self->emmcFinished;
        const uint64_t pendingCallbacks = self->emmcFinished - self->emmcCallbacksReturned;
        const uint64_t ioLba = self->emmcTransferLba;
        const uint64_t headMs = self->emmcHead && now >= self->emmcHead->queuedNs ?
                                (now - self->emmcHead->queuedNs) / nsPerMs : 0;
        const uint64_t priorityReads = self->emmcPriorityReads;
        const uint64_t mergedReads = self->emmcMergedReads;
        const uint64_t ioMs = self->emmcTransferStarted ? (now - self->emmcTransferStarted) / nsPerMs : 0;
        const uint64_t callbackMs = self->emmcCallbackStarted ? (now - self->emmcCallbackStarted) / nsPerMs : 0;
        const bool ioStalled = pendingIo && previousFinished == self->emmcFinished;
        const bool callbacksStalled = pendingCallbacks && previousCallbacks == self->emmcCallbacksReturned;
        previousFinished = self->emmcFinished;
        previousCallbacks = self->emmcCallbacksReturned;
        IOLockUnlock(self->emmcLock);
        const unsigned slot = 1u ^ __atomic_load_n(&emmcTraceSlot, __ATOMIC_RELAXED);
        auto &line = emmcTraceSample[slot];
        snprintf(line, sizeof(line),
                 "eMMC trace: %llu I/O done, %llu callbacks returned; %llu I/O pending, "
                 "active %llu ms (LBA %llu), head %llu ms; %llu callbacks pending, active %llu ms; "
                 "prioritized %llu, merged %llu",
                 previousFinished, previousCallbacks, pendingIo, ioMs, ioLba,
                 headMs, pendingCallbacks, callbackMs, priorityReads, mergedReads);
        __atomic_store_n(&emmcTraceSlot, slot, __ATOMIC_RELEASE);
        if (samples == 1 || (samples <= 72 && samples % 6 == 0) || ioStalled || callbacksStalled ||
            ioMs >= 2000 || callbackMs >= 2000) {
            IOLog("%s\n", line);
        }
    }
}
#endif

IOReturn NativeSwitchBlock::emmcSync()
{
#if SWITCH_EMMC_TIMING
    const uint64_t beganNs = switch_now_ns();
#endif
    IOLockLock(emmcLock);
    const uint64_t fence = emmcSubmitted;
#if SWITCH_EMMC_TIMING
    const uint64_t pending = fence - emmcFinished;
#endif
    // Anything already dequeued is within fence. Prevent newer requests from
    // overtaking anything else in fence until every waiting sync can finish.
    ++emmcSyncWaiters;
    while (emmcFinished < fence)
        IOLockSleep(emmcLock, &emmcFinished, THREAD_UNINT);
    --emmcSyncWaiters;
    IOLockUnlock(emmcLock);
#if SWITCH_EMMC_TIMING
    KDBG(kEmmcSyncKdbg, (switch_now_ns() - beganNs) / 1000, pending, 0, 0);
#endif
    // Accepted writes already wait for the card's programming state to end, with the cache disabled.
    return kIOReturnSuccess;
}

bool NativeSwitchBlock::setup()
{
    switch_emmc_boot_marker(0, "XNU EMMC DRIVER START");
    if (!emmc.setup())
        panic("eMMC root: no unique valid APFS target on the initialized eMMC user area");
    switch_emmc_boot_marker(1, "XNU EMMC APFS PARTITION FOUND");
    emmcLock = IOLockAlloc();
    if (!emmcLock)
        return false;
    emmcBuffer = static_cast<uint8_t *>(IOMalloc(kEmmcReadBatch * kSector));
    if (!emmcBuffer) {
        IOLockFree(emmcLock);
        emmcLock = nullptr;
        return false;
    }
#if SWITCH_EMMC_DMA_READS
    emmc.qualifyDmaReads(emmcBuffer);
#endif
    if (kEmmcReadBatch > 1)
        IOLog("eMMC: using up to %u sectors per read\n", static_cast<unsigned>(kEmmcReadBatch));
    rootWindow = emmc.window;
    maxSectors = maxWriteSectors = 128;
    thread_t thread = THREAD_NULL;
    if (kernel_thread_start(&NativeSwitchBlock::emmcWorker, this, &thread) != KERN_SUCCESS)
        panic("eMMC root: could not start the I/O worker");
    thread_deallocate(thread);
    if (kernel_thread_start(&NativeSwitchBlock::emmcCompletionWorker, this, &thread) != KERN_SUCCESS)
        panic("eMMC root: could not start the completion worker");
    thread_deallocate(thread);
#if SWITCH_EMMC_TRACE_IO
    if (kernel_thread_start(&NativeSwitchBlock::emmcTraceWorker, this, &thread) == KERN_SUCCESS)
        thread_deallocate(thread);
    else
        IOLog("eMMC: could not start the I/O trace worker\n");
#endif
    return true;
}

bool NativeSwitchBlock::setupSd()
{''')
    for method in ('suspend', 'resume', 'pagingOff', 'shutdown'):
        anchor = f'void NativeSwitchBlock::{method}()\n{{'
        guard = '    if (emmcLock)\n        return;'
        if method == 'shutdown':
            guard = '''    if (emmcLock) {
        if (panic_active() || !preemption_enabled())
            return;
        IOLockLock(emmcLock);
        emmcStopping = true;
        IOLockUnlock(emmcLock);
        (void)emmcSync();
        return;
    }'''
        replace(driver, anchor, anchor + '\n' + guard)
    anchor = '    owner->publishFiles();'
    replace(driver, anchor, '    if (!owner->emmcLock)\n    ' + anchor)
    anchor = '        features->setObject(kIOStorageFeaturePriority, kOSBooleanTrue);'
    replace(driver, anchor, '        if (!provider->emmcLock || kEmmcReadBatch > 1)\n    ' + anchor)
    anchor = '    owner->promote(window, extents, count, static_cast<uint8_t>(priority >> 6), cryptex);'
    replace(driver, anchor, '''    if (owner->emmcLock) {
        if (kEmmcReadBatch > 1) {
            IOLockLock(owner->emmcLock);
            for (UInt32 i = 0; i < count; ++i)
                emmcRaiseReads(owner->emmcHead, window->first + extents[i].blockStart, extents[i].blockCount,
                               static_cast<uint8_t>(priority >> 6));
            IOLockUnlock(owner->emmcLock);
        }
        return kIOReturnSuccess;
    }
''' + anchor)
    anchor = '    return shared ? kIOReturnUnsupported : owner->unmap(extents, count, window->count);'
    replace(driver, anchor, anchor.replace('return shared ?', 'return (shared || owner->emmcLock) ?'))
    anchor = '    gOwner->reportState("root wait timed out");'
    replace(driver, anchor, '    if (!gOwner->emmcLock)\n    ' + anchor)


def enable_root_trace(source, verbose_console):
    panic_save = source / 'diagnostics/switch/SwitchPanicSave.c'
    if verbose_console:
        enable_media_read_trace(source)
        replace(panic_save, 'static void draw_log_area(const char *title, const char *text, size_t length)\n{',
                'extern const char *switch_emmc_trace_last(void);\n\n'
                'extern void switch_media_read_panic_line(char *, size_t);\n'
                'static char media_read_line[COLS + 1];\n\n'
                'static void draw_log_area(const char *title, const char *text, size_t length)\n{\n'
                '    const unsigned log_end = media_read_line[0] ? ROWS - 4 :\n'
                '                             switch_emmc_trace_last()[0] ? ROWS - 3 : ROWS - 1;')
        replace(panic_save, 'if (rows + need > ROWS - 2 - LOG_ROW)',
                'if (rows + need > log_end - 1 - LOG_ROW)')
        replace(panic_save, 'draw(LOG_ROW + 1, ROWS - 1, text + start, length - start, kGrey);',
                'draw(LOG_ROW + 1, log_end, text + start, length - start, kGrey);')
        replace(panic_save, '    clear_rows(ROWS - 1, ROWS);',
                '    if (media_read_line[0]) {\n'
                '        clear_rows(ROWS - 4, ROWS - 3);\n'
                '        drawz(ROWS - 4, ROWS - 3, media_read_line, SWITCH_WHITE);\n'
                '    }\n'
                '    const char *trace = switch_emmc_trace_last();\n'
                '    if (trace[0]) {\n'
                '        clear_rows(ROWS - 3, ROWS - 1);\n'
                '        drawz(ROWS - 3, ROWS - 1, trace, SWITCH_WHITE);\n'
                '    }\n'
                '    clear_rows(ROWS - 1, ROWS);')
        logged = '    const volatile uint8_t *xnu = (const volatile uint8_t *)gPanicBase;\n'
        replace(panic_save, logged, '    switch_media_read_panic_line(media_read_line, sizeof(media_read_line));\n'
                + logged)
        replace(panic_save, '        keep_stackshot(xnu, XNU_LOG_BYTES);\n        seal(2);',
                '        keep_stackshot(xnu, XNU_LOG_BYTES);\n'
                '        const char *trace = switch_emmc_trace_last();\n'
                '        if (trace[0]) {\n'
                '            puts_("\\n");\n'
                '            puts_(trace);\n'
                '            puts_("\\n");\n'
                '        }\n'
                '        puts_(media_read_line);\n'
                '        puts_("\\n");\n'
                '        seal(2);')
        replace(panic_save, '        kdb_printf_unbuffered("\\npanic (cpu %u): %s\\n", panic_cpu, panic_line);',
                '        kdb_printf_unbuffered("\\npanic (cpu %u): %s\\n", panic_cpu, panic_line);\n'
                '    const char *trace = switch_emmc_trace_last();\n'
                '    if (!screen_taken && media_read_line[0])\n'
                '        kdb_printf_unbuffered("%s\\n", media_read_line);\n'
                '    if (!screen_taken && trace[0])\n'
                '        kdb_printf_unbuffered("%s\\n", trace);')
    with panic_save.open('a') as out:
        if verbose_console:
            out.write(r'''

/* Keep the native video console as the only framebuffer writer. */
void switch_emmc_boot_stop_count(void);
void switch_emmc_boot_stop_count(void) {}

void switch_emmc_boot_marker(unsigned row, const char *message);
void switch_emmc_boot_marker(unsigned row, const char *message)
{
    if (row != 8)
        kdb_printf_unbuffered("%s\n", message);
}
''')
        else:
            out.write(r'''

// Boot markers and a live I/O count before graphics takes ownership.
static bool emmc_boot_count_stopped;
void switch_emmc_boot_stop_count(void);
void switch_emmc_boot_stop_count(void)
{
    __atomic_store_n(&emmc_boot_count_stopped, true, __ATOMIC_RELAXED);
}

void switch_emmc_boot_marker(unsigned row, const char *message);
void switch_emmc_boot_marker(unsigned row, const char *message)
{
    if (screen && row < 10 &&
        (row != 8 || !__atomic_load_n(&emmc_boot_count_stopped, __ATOMIC_RELAXED))) {
        const unsigned y = row < 4 ? 580 + row * 20 : 400 + (row - 4) * 20;
        char line[64];
        unsigned i = 0;
        for (; i < sizeof(line) - 1 && message[i]; ++i)
            line[i] = message[i];
        for (; i < sizeof(line) - 1; ++i)
            line[i] = ' ';
        line[i] = 0;
        (void)switch_diag_text(screen, 16, y, 704, line, sizeof(line), SWITCH_GREEN);
        __asm__ volatile("dsb sy" ::: "memory");
    }
}
''')
    root_boot = source / 'diagnostics/switch/SwitchRootBoot.c'
    replace(root_boot, 'extern int switch_block_publish(void);',
            'extern int switch_block_publish(void);\n'
            'extern void switch_emmc_boot_marker(unsigned, const char *);')
    replace(root_boot, '    switch_board_start();',
            '    switch_emmc_boot_marker(3, "XNU ROOT BLOCK DEVICE PUBLISHED");\n'
            '    switch_board_start();')
    bsd_boot = source / 'kernel/switch/boot/bsd_init.c'
    replace(bsd_boot, 'void switch_boot_mountroot_begin(void)\n{',
            'extern void switch_emmc_boot_marker(unsigned, const char *);\n\n'
            'void switch_boot_mountroot_begin(void)\n{\n'
            '    switch_emmc_boot_marker(6, "XNU APFS ROOT MOUNT ENTER");')
    replace(bsd_boot, '    switch_root_event(7, err, 0);',
            '    switch_emmc_boot_marker(6, err ? "XNU APFS ROOT MOUNT FAILED" : "XNU APFS ROOT MOUNTED");\n'
            '    switch_root_event(7, err, 0);')
    bsd_find = source / 'kernel/xnu-10063.141.1/iokit/bsddev/IOKitBSDInit.cpp'
    finder = 'IOFindBSDRoot( char * rootName, unsigned int rootNameSize,\n    dev_t * root, u_int32_t * oflags )\n{'
    replace(bsd_find, 'kern_return_t\n' + finder,
            'extern "C" void switch_emmc_boot_marker(unsigned, const char *);\n\nkern_return_t\n' + finder +
            '\n\tswitch_emmc_boot_marker(4, "XNU WAITING FOR ROOT VOLUME");')
    replace(bsd_find, '\tif (service && mediaProperty) {',
            '\tif (service)\n\t\tswitch_emmc_boot_marker(5, "XNU ROOT VOLUME MATCHED");\n'
            '\tif (service && mediaProperty) {')
    launchd = source / 'kernel/xnu-10063.141.1/bsd/kern/kern_exec.c'
    entry = 'void\nload_init_program(proc_t p)\n{'
    replace(launchd, entry, 'extern void switch_emmc_boot_marker(unsigned, const char *);\n'
            'extern void switch_emmc_boot_stop_count(void);\n\n' + entry +
            '\n\tswitch_emmc_boot_marker(7, "XNU PREPARING LAUNCHD");')
    replace(launchd, '\tswitch_boot_steps_mark(&steps, "cryptexes");',
            '\tswitch_emmc_boot_marker(7, "XNU SYSTEMOS MOUNTED");\n'
            '\tswitch_boot_steps_mark(&steps, "cryptexes");')
    replace(launchd, '\tswitch_boot_steps_mark(&steps, "Data and its files");',
            '\tswitch_emmc_boot_marker(7, "XNU DATA MOUNTED");\n'
            '\tswitch_emmc_boot_stop_count();\n'
            '\tswitch_boot_steps_mark(&steps, "Data and its files");')
    if verbose_console:
        replace(launchd, '\tswitch_boot_steps_log(&steps, "before launchd");',
                '\tswitch_emmc_boot_marker(7, "XNU PRE-LAUNCHD SETUP COMPLETE");\n'
                '\tswitch_boot_steps_log(&steps, "before launchd");')


def enable_warm_reset_trace(source):
    panic = source / 'diagnostics/switch/SwitchPanicSave.c'
    replace(panic, 'static unsigned save_on, hekate_on, reboot_s;',
            'static unsigned save_on, hekate_on = 1, reboot_s;')
    replace(panic, 'static void __attribute__((noreturn)) pmc_reset(void)',
            'static void __attribute__((noreturn)) pmc_reset(bool try_direct)')
    start = '    register uint64_t x0 __asm__("x0") = PSCI_SYSTEM_RESET;'
    end = '                       "x16", "x17", "memory");'
    text = panic.read_text()
    first = text.index(start)
    last = text.index(end, first) + len(end)
    smc = text[first:last]
    replace(panic, smc, '    if (!try_direct || !car) {\n' +
            '\n'.join('    ' + line for line in smc.splitlines()) + '\n    }')
    text = panic.read_text()
    if text.count('    pmc_reset();') != 2:
        raise SystemExit('Unexpected panic reset call sites')
    panic.write_text(text.replace('    pmc_reset();', '    pmc_reset(false);'))
    replace(panic, '    switch_power_trail_flag_now(SWITCH_MARK_FLAG_PANIC_RESET);\n    pmc_reset(false);',
            '    switch_power_trail_flag_now(SWITCH_MARK_FLAG_PANIC_RESET);\n'
            '    const char *reset_line = car ? "Requesting direct warm reset; Hekate panic dump marked." :\n'
            '                                   "Requesting firmware warm reset; Hekate panic dump marked.";\n'
            '    if (screen_taken) {\n'
            '        clear_rows(ROWS - 1, ROWS);\n'
            '        drawz(ROWS - 1, ROWS, reset_line, SWITCH_GREEN);\n'
            '        drain();\n'
            '    } else {\n'
            '        kdb_printf_unbuffered("%s\\n", reset_line);\n'
            '    }\n'
            '    wait_us(1000000);\n'
            '    pmc_reset(true);')


def enable_media_read_trace(source):
    vnode_ops = source / 'kernel/xnu-10063.141.1/bsd/vfs/vfs_vnops.c'
    replace(vnode_ops, '#include <sys/systm.h>\n',
            '#include <sys/systm.h>\n#include <kern/clock.h>\n#include <mach/mach_time.h>\n')
    anchor = 'static int\nvn_read(struct fileproc *fp, struct uio *uio, int flags, vfs_context_t ctx)\n'
    replace(vnode_ops, anchor, r'''/* Pinned eMMC boot diagnosis: snapshot mediaserverd reads without
 * touching a vnode or taking a lock in the panic path. */
enum { MEDIA_READ_FREE, MEDIA_READ_FILLING, MEDIA_READ_ACTIVE };
static struct media_read_probe {
    unsigned state;
    uint64_t started;
    off_t offset;
    user_ssize_t bytes;
    char name[64];
} media_reads[8];

static struct media_read_probe *
media_read_begin(vnode_t vp, struct uio *uio, vfs_context_t ctx)
{
    proc_t p = vfs_context_proc(ctx);
    if (!p || strcmp(proc_best_name(p), "mediaserverd"))
        return NULL;
    for (unsigned i = 0; i < sizeof(media_reads) / sizeof(media_reads[0]); ++i) {
        struct media_read_probe *probe = &media_reads[i];
        unsigned free_state = MEDIA_READ_FREE;
        if (!__atomic_compare_exchange_n(&probe->state, &free_state, MEDIA_READ_FILLING,
                                         false, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED))
            continue;
        const char *name = vnode_getname(vp);
        strlcpy(probe->name, name ? name : "(unnamed)", sizeof(probe->name));
        if (name)
            vnode_putname(name);
        probe->offset = uio_offset(uio);
        probe->bytes = uio_resid(uio);
        probe->started = mach_absolute_time();
        __atomic_store_n(&probe->state, MEDIA_READ_ACTIVE, __ATOMIC_RELEASE);
        return probe;
    }
    return NULL;
}

/* Called after the other CPUs have halted. */
void switch_media_read_panic_line(char *, size_t);
void switch_media_read_panic_line(char *line, size_t size)
{
    const struct media_read_probe *oldest = NULL;
    unsigned active = 0;
    for (unsigned i = 0; i < sizeof(media_reads) / sizeof(media_reads[0]); ++i) {
        const struct media_read_probe *probe = &media_reads[i];
        if (__atomic_load_n(&probe->state, __ATOMIC_ACQUIRE) == MEDIA_READ_ACTIVE) {
            ++active;
            if (!oldest || probe->started < oldest->started)
                oldest = probe;
        }
    }
    if (!oldest) {
        strlcpy(line, "mediaserverd: no tracked file read active", size);
        return;
    }
    uint64_t ns = 0;
    absolutetime_to_nanoseconds(mach_absolute_time() - oldest->started, &ns);
    snprintf(line, size, "mediaserverd: %u reads; oldest %llu ms, %s @ %lld, %lld bytes",
             active, (unsigned long long)(ns / 1000000), oldest->name,
             (long long)oldest->offset, (long long)oldest->bytes);
}

''' + anchor)
    call = '\terror = vn_read_common(vp, uio, fp->fp_glob->fg_flag, ctx);'
    replace(vnode_ops, call, '\tstruct media_read_probe *probe = media_read_begin(vp, uio, ctx);\n'
            + call + '\n\tif (probe)\n'
            '\t\t__atomic_store_n(&probe->state, MEDIA_READ_FREE, __ATOMIC_RELEASE);')


def radio_trace(source):
    wlan = source / 'drivers/SwitchWLAN/SwitchWLANAwdl.cpp'
    bt = source / 'drivers/SwitchBluetooth/SwitchBluetooth.cpp'
    awdl = wlan.parent / 'awdl'
    # Radio 4: 21H461 falls back to IOCTL for queries, but event monitoring
    # requires the awdl0 user client. Scope the existing grant to this service.
    role = '''#elif defined(SWITCH_IPSW_KIND_21H461)
#define SWITCH_A80211_AWDL_ROLE "AWDL"'''
    replace(awdl/'awdl_apple80211.h', role, role + '''
#define SWITCH_A80211_AWDL_CLIENT_PROCESS "wifip2pd,wifid"''')
    monitor = '''void onMonitorStart(void *, SwitchIO80211UserClient *client)
{'''
    replace(wlan, monitor, monitor + '''
    radioProbe(4, 1, 0, 0, 0);''')
    anchor = '''            return switch_awdl_service_request(f, data, in, now);
#else
            return EOPNOTSUPP;'''
    replace(awdl/'awdl_apple80211.c', anchor, '''            return switch_awdl_service_request(f, data, in, now);
#else
            // 21H461 has no service table. Clearing an empty table is idempotent.
            // Accept only the exact v1 wildcard deletion seen at daemon startup.
            if (data && in == sizeof(struct a80211_peer_service_request)) {
                static const struct a80211_peer_service_request clear_all = {.version = 1, .delete_request = 1};
                if (!memcmp(data, &clear_all, sizeof clear_all))
                    return 0;
            }
            return EOPNOTSUPP;''')
    anchor = '''#else
    CHECK(a80211_awdl_request(&f, 1, A80211_IOC_AWDL_PEER_SERVICE_REQUEST, &val, data, &len, sizeof data, 0) ==
          EOPNOTSUPP);
#endif'''
    replace(awdl/'test/test_awdl.c', anchor, '''#else
    for (unsigned i = 0; i < 2; i++)
        CHECK(a80211_awdl_request(&f, 1, A80211_IOC_AWDL_PEER_SERVICE_REQUEST, &val, data, &len, sizeof data, 0) == 0);
    CHECK(!f.enabled && !awdl_core_running(f.core));
    for (unsigned i = 0; i < 20; i++) {
        data[i] ^= 1;
        CHECK(a80211_awdl_request(&f, 1, A80211_IOC_AWDL_PEER_SERVICE_REQUEST, &val, data, &len, sizeof data, 0) ==
              EOPNOTSUPP);
        data[i] ^= 1;
    }
    len = 19;
    CHECK(a80211_awdl_request(&f, 1, A80211_IOC_AWDL_PEER_SERVICE_REQUEST, &val, data, &len, sizeof data, 0) ==
          EOPNOTSUPP);
#endif''')
    # Keep the link table, initializer and counter updates under the same flag
    # as the debug-only stats consumer. Limit this override to Bluetooth.
    replace(bt, '#include "SwitchBluetoothLinks.h"', '''#pragma push_macro("SWITCH_STATS_IO")
#undef SWITCH_STATS_IO
#define SWITCH_STATS_IO 1
#include "SwitchBluetoothLinks.h"''')
    anchor = '#define SWITCH_BT_STATS 0\n#endif'
    replace(bt, anchor, anchor + '\n#pragma pop_macro("SWITCH_STATS_IO")')
    # Distinguish missing reports from disabled events or rejected commands.
    # Each status is 0 before first completion, then 0x100 | HCI status.
    anchor = '        uint32_t actions;'
    replace(bt, anchor, '''        uint32_t extReports, directedReports, metaMask, advMask;
        uint32_t scanInterval, scanWindow, scanPolicy, scanType, duplicates;
        uint32_t scanOffload, scanApcf, scanFilters, advOn, advOff;
        uint32_t maskStatus, leMaskStatus, scanStatus, paramsStatus, advStatus;
        uint32_t scanFailures, lastFailure, extScanOn;
''' + anchor)
    anchor = '                ++st.leOther;'
    replace(bt, anchor, '''                if (sub == 0x0d && at(2) >= 2)
                    st.extReports += at(4);
                if (sub == 0x0b && at(2) >= 2)
                    st.directedReports += at(4);
''' + anchor)
    anchor = '            countCompletion(opcode, static_cast<uint8_t>(was));'
    replace(bt, anchor, anchor + '''
            const uint32_t radioStatus = 0x100u | static_cast<uint8_t>(was);
            if (opcode == OP_SET_EVENT_MASK) st.maskStatus = radioStatus;
            if (opcode == 0x2001) st.leMaskStatus = radioStatus;
            if (opcode == 0x200a || opcode == 0x2039) st.advStatus = radioStatus;
            if (opcode == 0x200b || opcode == 0x2041) st.paramsStatus = radioStatus;
            if (opcode == OP_LE_SET_SCAN_ENABLE || opcode == 0x2042) st.scanStatus = radioStatus;
            if (was && (opcode == 0x200b || opcode == 0x200c || opcode == 0x2041 || opcode == 0x2042)) {
                ++st.scanFailures;
                st.lastFailure = (static_cast<uint32_t>(opcode) << 8) | static_cast<uint8_t>(was);
            }''')
    anchor = '    if (opcode == OP_LE_SET_SCAN_ENABLE && length) {'
    replace(bt, anchor, '''#if SWITCH_BT_STATS
    if (opcode == OP_SET_EVENT_MASK && length == 8)
        st.metaMask = 0x100u | params[7]; // LE Meta event is bit 5 of byte 7.
    if (opcode == 0x2001 && length == 8)
        st.advMask = 0x10000u | le16(params); // legacy bit 1, extended bit 12
    if ((opcode == OP_LE_SET_SCAN_ENABLE || opcode == 0x2042) && length >= 2 && params[0]) {
        if (opcode == 0x2042) ++st.extScanOn;
        st.scanOffload = fwOffload ? 1u : 0u;
        st.scanApcf = leFilter.apcf ? 1u : 0u;
        st.scanFilters = leFilter.programmedCount;
        st.duplicates = params[1];
    }
    if ((opcode == 0x200a || opcode == 0x2039) && length) {
        if (params[0]) ++st.advOn;
        else ++st.advOff;
    }
#endif
''' + anchor)
    anchor = '        memcpy(appliedLeScan, params, length);'
    replace(bt, anchor, '''#if SWITCH_BT_STATS
        if (length == 7) {
            st.scanType = params[0];
            st.scanInterval = le16(params + 1);
            st.scanWindow = le16(params + 3);
            st.scanPolicy = params[6];
        }
#endif
''' + anchor)
    fields = ('le leOther vendor extReports directedReports metaMask advMask scanInterval scanWindow '
              'scanPolicy scanType duplicates scanOffload scanApcf scanFilters advOn advOff maskStatus '
              'leMaskStatus scanStatus paramsStatus advStatus scanFailures lastFailure extScanOn').split()
    # Publish at the existing periodic log point, outside the hardware lock.
    publish = '\n'.join(f'    setProperty("Radio{k[0].upper()}{k[1:]}", n.{k}, 32);' for k in fields)
    anchor = 'int awdlRequest(ifnet_t ifp, bool set, apple80211req &rq)'
    replace(wlan, anchor, '''// Keep the first requests available after boot, even if wifip2pd gives up.
// Store numeric metadata only. No addresses, tokens, SSIDs or packet contents.
void radioProbe(unsigned path, int32_t type, uint32_t capacity, uint32_t length, int error,
                uint32_t detail = 0)
{
    static unsigned count;
    if (__atomic_load_n(&count, __ATOMIC_RELAXED) >= 64)
        return;
    IOService *service = nullptr;
    uint32_t flags = 0, rx = 0;
    radioLocked([&] {
        service = gService;
        if (service)
            service->retain();
        flags = (gSoft ? 1u : 0u) | (gActivationCommitted ? 2u : 0u) | (gRadioState.ready ? 4u : 0u);
        if (gCore)
            rx = awdl_core_stats(gCore)->af_rx;
    });
    if (!service)
        return;
    unsigned index = __atomic_fetch_add(&count, 1u, __ATOMIC_RELAXED);
    if (index < 64) {
        char key[24], value[144];
        snprintf(key, sizeof(key), "RadioProbe%02u", index);
        snprintf(value, sizeof(value), "path=%u type=%d cap=%u len=%u err=%d flags=%u rx=%u detail=%u",
                 path, type, capacity, length, error, flags, rx, detail);
        service->setProperty(key, value);
    }
    service->release();
}

''' + anchor)
    anchor = '    if (rq.req_len > kMaxRequest || (set && rq.req_len && !rq.req_data))\n        return EINVAL;'
    replace(wlan, anchor, anchor.splitlines()[0] + ''' {
        radioProbe(set ? 1 : 0, rq.req_type, rq.req_len, 0, EINVAL);
        return EINVAL;
    }''')
    anchor = '    if (!e && !set)\n        rq.req_len = length;'
    replace(wlan, anchor, anchor + '''
    uint32_t detail = 0;
    if (set && data && e != EFAULT && rq.req_type == A80211_IOC_AWDL_PEER_SERVICE_REQUEST &&
        capacity >= sizeof(a80211_peer_service_request)) {
        a80211_peer_service_request req = {};
        memcpy(&req, data, sizeof(req));
        bool any = false, broadcast = true;
        for (auto byte : req.peer) {
            any |= byte != 0;
            broadcast &= byte == 255;
        }
        detail = (req.version == 1 ? 1u : 0u) | (req.delete_request ? 2u : 0u) |
                 (req.aw_offset ? 4u : 0u) | (req.token ? 8u : 0u) |
                 (req.expect_fragmented_response ? 16u : 0u) | (any ? 32u : 0u) |
                 (broadcast ? 64u : 0u) | (req.data_len ? 128u : 0u);
    }
    radioProbe(set ? 1 : 0, rq.req_type, capacity, length, e, detail);''')
    anchor = '        e = a80211_awdl_request(&gFacade, 0, type, val, out, len, capacity, nowTsf());\n    });'
    replace(wlan, anchor, anchor + '\n    radioProbe(2, type, capacity, e ? 0 : *len, e);')
    replace(wlan, '        return changeAddress(ifp, mac);',
            '''        const int status = changeAddress(ifp, mac);
        radioProbe(3, 1, 0, 0, status);
        return status;''')
    replace(wlan, '''        if (mtu <= 0 || mtu > (gSoft ? 1500 : SWITCH_AWDL_MTU))
            return EINVAL;
        return ifnet_set_mtu(ifp, static_cast<uint32_t>(mtu));''',
            '''        const int status = mtu <= 0 || mtu > (gSoft ? 1500 : SWITCH_AWDL_MTU)
                               ? EINVAL : ifnet_set_mtu(ifp, static_cast<uint32_t>(mtu));
        radioProbe(3, 2, static_cast<uint32_t>(mtu), 0, status);
        return status;''')
    anchor = '    os_log(OS_LOG_DEFAULT,\n           "SwitchBluetooth: transport %llu ms:'
    replace(bt, anchor, publish + '\n' + '''    setProperty("RadioScanOn", n.scanOn, 32);
    setProperty("RadioScanOff", n.scanOff, 32);
    setProperty("RadioLEReports", n.leAdvReports, 32);
    setProperty("RadioLEEvents", n.leAdv, 32);
    setProperty("RadioAdvFixed", n.advFixed, 32);
''' + anchor)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('source', type=Path)
    parser.add_argument('--root-driver', action='store_true')
    parser.add_argument('--verbose-console', action='store_true')
    parser.add_argument('--multiblock', action='store_true')
    parser.add_argument('--warm-reset-trace', action='store_true')
    parser.add_argument('--flight-recorder', action='store_true')
    parser.add_argument('--emmc-timing', action='store_true')
    parser.add_argument('--emmc-dma-reads', action='store_true')
    parser.add_argument('--development-bootstrap', action='store_true')
    parser.add_argument('--shutdown-trace', action='store_true')
    args = parser.parse_args()
    if (args.verbose_console or args.multiblock) and not args.root_driver:
        parser.error('--verbose-console and --multiblock require --root-driver')
    if args.warm_reset_trace and not args.verbose_console:
        parser.error('--warm-reset-trace requires --verbose-console')
    if args.flight_recorder and not args.root_driver:
        parser.error('--flight-recorder requires --root-driver')
    if args.emmc_timing and not args.flight_recorder:
        parser.error('--emmc-timing requires --flight-recorder')
    if args.emmc_dma_reads and not args.multiblock:
        parser.error('--emmc-dma-reads requires --multiblock')
    if args.development_bootstrap and not args.root_driver:
        parser.error('--development-bootstrap requires --root-driver')
    if args.shutdown_trace and not args.root_driver:
        parser.error('--shutdown-trace requires --root-driver')
    main(args.source, args.root_driver, args.verbose_console, args.multiblock,
         args.warm_reset_trace, args.flight_recorder, args.emmc_timing, args.emmc_dma_reads,
         args.development_bootstrap, args.shutdown_trace)
