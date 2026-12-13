"""Prepare a diagnostic-only source tree for one inherited eMMC sector read."""

import sys
from pathlib import Path


def replace(path, original, replacement):
    contents = path.read_text()
    if contents.count(original) != 1:
        raise SystemExit(f'Unexpected source in {path}: {original[:80]}')
    path.write_text(contents.replace(original, replacement))


def main(source):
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

    driver = source / 'drivers/NativeSwitchBlock/NativeSwitchBlock.cpp'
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
    replace(source / 'boot/defs.bzl', '            boot_script = depset([script_text]),',
            '            boot_script = depset([script_text]),\n'
            '            emmc_probe = depset([bl33]),')


if __name__ == '__main__':
    main(Path(sys.argv[1]))
