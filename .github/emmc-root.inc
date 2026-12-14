// Read/write transport for the eMMC user area inherited from Switchroot.
// This file is inserted into the experimental NativeSwitchBlock variant.
namespace {
constexpr uint64_t kEmmcPage = 0x700b0000;
constexpr uint32_t kEmmcControllerOffset = 0x600;
constexpr uint32_t kEmmcSector = 512;
constexpr uint16_t kEmmcWriteBatch = SWITCH_EMMC_MULTIBLOCK ? 32 : 1;
constexpr uint16_t kEmmcReadBatch = SWITCH_EMMC_MULTIBLOCK ? 128 : 1;
constexpr uint32_t kEmmcRca = 1u << 16;
constexpr uint32_t kEmmcR1Error = 0xfdffe008u;
constexpr uint32_t kEmmcReadyTransfer = 0x900;
constexpr uint32_t kEmmcStateMask = 0x1f00;
constexpr uint32_t kEmmcTimeoutUs = 500000;

#if SWITCH_EMMC_TIMING
// DBG_DRIVERS / 18 is in the flight recorder's boot filter. All durations are microseconds.
constexpr uint32_t emmcTimingCode(uint32_t code)
{
    return (6u << 24) | (18u << 16) | (code << 2);
}
// Transfer arguments: elapsed, sector count, LBA, result (0 failure, 1 PIO, 2 SDMA).
constexpr uint32_t kEmmcReadTransferKdbg = emmcTimingCode(0x3c8);
constexpr uint32_t kEmmcWriteTransferKdbg = emmcTimingCode(0x3c9);
// Request arguments: queue wait, worker service, completion wait, callback run.
constexpr uint32_t kEmmcReadRequestKdbg = emmcTimingCode(0x3ca);
constexpr uint32_t kEmmcWriteRequestKdbg = emmcTimingCode(0x3cb);
// Sync arguments: elapsed and outstanding requests at entry.
constexpr uint32_t kEmmcSyncKdbg = emmcTimingCode(0x3cc);
#endif

// Dedicated GPT type f257478c-226d-4b7e-a64a-3f4989de1ec5, in on-disk byte order.
constexpr uint8_t kEmmcRootType[16] = {0x8c, 0x47, 0x57, 0xf2, 0x6d, 0x22, 0x7e, 0x4b,
                                        0xa6, 0x4a, 0x3f, 0x49, 0x89, 0xde, 0x1e, 0xc5};

struct EmmcRequest {
    EmmcRequest *next;
    IOMemoryDescriptor *buffer;
    uint64_t lba, count, queuedNs;
    bool write;
    uint8_t priority, bypasses;
    IOStorageCompletion completion;
    IOReturn status;
    uint64_t done;
#if SWITCH_EMMC_TIMING
    uint64_t selectedNs = 0, servicedNs = 0;
#endif
};

void emmcEnqueue(EmmcRequest *&head, EmmcRequest *&tail, EmmcRequest *request)
{
    request->next = nullptr;
    if (tail)
        tail->next = request;
    else
        head = request;
    tail = request;
}

EmmcRequest *emmcDequeue(EmmcRequest *&head, EmmcRequest *&tail)
{
    auto *request = head;
    head = request->next;
    request->next = nullptr;
    if (!head)
        tail = nullptr;
    return request;
}

// Prefer an urgent read within the run at the head. Writes separate runs and
// always retain their FIFO position. Bound the number of times the head can wait.
EmmcRequest *emmcPick(EmmcRequest *&head, EmmcRequest *&tail, bool allowPriority)
{
    constexpr unsigned maxScan = 64, maxBypasses = 4;
    if (!allowPriority || head->write || head->priority == 0 || head->bypasses == maxBypasses)
        return emmcDequeue(head, tail);

    EmmcRequest *beforeBest = nullptr;
    uint8_t best = head->priority;
    unsigned scanned = 0;
    for (auto *prev = head; prev->next && !prev->next->write && scanned < maxScan; prev = prev->next, ++scanned) {
        if (prev->next->priority < best) {
            beforeBest = prev;
            best = prev->next->priority;
            if (!best)
                break;
        }
    }
    if (!beforeBest)
        return emmcDequeue(head, tail);

    auto *picked = beforeBest->next;
    beforeBest->next = picked->next;
    if (tail == picked)
        tail = beforeBest;
    picked->next = nullptr;
    ++head->bypasses;
    return picked;
}

void emmcRaiseReads(EmmcRequest *head, uint64_t lba, uint64_t count, uint8_t priority)
{
    for (auto *request = head; request; request = request->next) {
        if (!request->write && request->priority > priority &&
            count && request->lba < lba + count && lba < request->lba + request->count)
            request->priority = priority;
    }
}

// Only batch the FIFO head with already queued, adjacent reads of the same
// priority. Pending writes and sync fences remain boundaries.
uint16_t emmcTakeReadRun(EmmcRequest *first, EmmcRequest *&head, EmmcRequest *&tail)
{
    uint16_t blocks = static_cast<uint16_t>(first->count);
    auto *last = first;
    while (head && !head->write && head->priority == first->priority &&
           head->lba == first->lba + blocks && head->count <= static_cast<uint64_t>(kEmmcReadBatch - blocks)) {
        auto *next = emmcDequeue(head, tail);
        last->next = next;
        last = next;
        blocks += static_cast<uint16_t>(next->count);
    }
    last->next = nullptr;
    return blocks;
}

struct SwitchEmmcRoot {
    volatile uint8_t *host = nullptr;
    SwitchSdWindow window = {};
    uint32_t capacity = 0;
    bool failed = false;
#if SWITCH_EMMC_DMA_READS
    switch_dma_buffer readDma = {};
    // A read is at most 64 KiB and never reaches a 512 KiB SDMA boundary.
    static constexpr uint32_t dmaBoundary = 512 * 1024;
    static constexpr uint16_t dmaBoundaryBits = 7u << 12;
    static constexpr uint32_t dmaInterrupt = 1u << 3;
    static_assert(kEmmcReadBatch * kEmmcSector < dmaBoundary);
#endif

    bool waitStatus(uint32_t bit, uint32_t presentBit = 0, uint32_t unexpected = 0) const
    {
        constexpr uint32_t error = 1u << 15;
        constexpr uint32_t fastPollUs = 75;
        // Status includes errors even if the requested completion bit never arrives.
        uint64_t deadline = 0, fastPollEnd = 0;
        if (SWITCH_EMMC_MULTIBLOCK)
            clock_interval_to_deadline(fastPollUs, NSEC_PER_USEC, &fastPollEnd);
        clock_interval_to_deadline(kEmmcTimeoutUs, NSEC_PER_USEC, &deadline);
        for (;;) {
            const uint32_t status = switch_mmio_read32(host, 0x30);
            if (status & (error | unexpected))
                return false;
            if (presentBit ? (switch_mmio_read32(host, 0x24) & presentBit) : (status & bit))
                return true;
            const uint64_t now = mach_absolute_time();
            if (now >= deadline)
                return false;
            // Adjacent FIFO blocks often become ready in less than a scheduler tick.
            if (now < fastPollEnd)
                continue;
            IOSleep(1);
        }
    }

    bool command(uint16_t index, uint32_t argument, uint32_t &r1)
    {
        constexpr uint16_t r1Flags = 0x1a;
        switch_mmio_write32(host, 0x30, 0xffffffff);
        switch_mmio_write32(host, 0x08, argument);
        switch_mmio_write16(host, 0x0e, static_cast<uint16_t>((index << 8) | r1Flags));
        if (!waitStatus(1))
            return false;
        r1 = switch_mmio_read32(host, 0x10);
        return !(r1 & kEmmcR1Error);
    }

    bool ready()
    {
        uint64_t deadline = 0;
        clock_interval_to_deadline(kEmmcTimeoutUs, NSEC_PER_USEC, &deadline);
        for (;;) {
            if (!switch_mmio_wait32(host, 0x24, 1, 0, kEmmcTimeoutUs))
                return false;
            uint32_t r1 = 0;
            if (!command(13, kEmmcRca, r1))
                return false;
            if ((r1 & kEmmcStateMask) == kEmmcReadyTransfer)
                return true;
            if (mach_absolute_time() >= deadline)
                return false;
            IOSleep(1);
        }
    }

    bool transferBlocks(uint16_t index, uint32_t argument, uint16_t count, uint8_t *bytes, bool write,
                        bool dmaRead = false)
    {
        constexpr uint32_t readReady = 1u << 5, writeReady = 1u << 4;
        constexpr uint16_t dataR1 = 0x3a;
        constexpr uint16_t multiBlock = (1u << 5) | (1u << 1);
#if SWITCH_EMMC_DMA_READS
        const size_t length = static_cast<size_t>(count) * kEmmcSector;
        if (dmaRead && (write || !readDma.va || !length || length > readDma.size))
            return false;
#endif
        if (!switch_mmio_wait32(host, 0x24, 3, 0, kEmmcTimeoutUs))
            return false;
        if (count > 1) {
            // Explicit CMD23 closes the transfer at the card after this many blocks.
            // The host has the same count and does not issue an automatic stop.
            uint32_t r1 = 0;
            if (!command(23, count, r1))
                return false;
        }
#if SWITCH_EMMC_DMA_READS
        uint8_t control = 0;
        uint32_t statusEnable = 0;
        if (dmaRead) {
            constexpr uint8_t dmaSelect = 0x18;
            constexpr uint16_t hostVersion4 = 1u << 12;
            control = switch_mmio_read8(host, 0x28);
            statusEnable = switch_mmio_read32(host, 0x34);
            switch_dcache_clean_invalidate(readDma.va, length);
            // HOST_CONTROL is one byte; do not acknowledge events or alter the adjacent POWER register.
            switch_mmio_write8(host, 0x28, static_cast<uint8_t>(control & ~dmaSelect));
            if (switch_mmio_read16(host, 0x3e) & hostVersion4) {
                switch_mmio_write32(host, 0x58, static_cast<uint32_t>(readDma.pa));
                switch_mmio_write32(host, 0x5c, 0);
            } else {
                switch_mmio_write32(host, 0, static_cast<uint32_t>(readDma.pa));
            }
            switch_mmio_write32(host, 0x34, statusEnable | dmaInterrupt);
        }
#endif
        switch_mmio_write32(host, 0x30, 0xffffffff);
        uint16_t blockSize = kEmmcSector;
        uint32_t unexpected = 0;
#if SWITCH_EMMC_DMA_READS
        if (dmaRead) {
            blockSize |= dmaBoundaryBits;
            unexpected = dmaInterrupt;
        }
#endif
        switch_mmio_write16(host, 0x04, blockSize);
        switch_mmio_write16(host, 0x06, count);
        switch_mmio_write32(host, 0x08, argument);
        switch_mmio_write16(host, 0x0c, (write ? 0 : (1u << 4)) | (count > 1 ? multiBlock : 0) | (dmaRead ? 1 : 0));
        switch_mmio_write16(host, 0x0e, static_cast<uint16_t>((index << 8) | dataR1));
        const uint32_t readyBit = write ? writeReady : readReady;
        // Once a multi-block transfer starts, the FIFO may stay ready across
        // adjacent blocks without another buffer-ready interrupt edge.
        const uint32_t presentBit = count > 1 ? (write ? (1u << 10) : (1u << 11)) : 0;
        if (!waitStatus(1, 0, unexpected) || (switch_mmio_read32(host, 0x10) & kEmmcR1Error))
            return false;
#if SWITCH_EMMC_DMA_READS
        if (dmaRead) {
            if (!waitStatus(2, 0, unexpected))
                return false;
            switch_dcache_invalidate(readDma.va, length);
            if (bytes != readDma.va)
                memcpy(bytes, readDma.va, length);
            switch_mmio_write32(host, 0x30, 3);
            switch_mmio_write32(host, 0x34, statusEnable);
            switch_mmio_write8(host, 0x28, control);
            return true;
        }
#endif
        for (uint16_t block = 0; block < count; ++block) {
            if (!waitStatus(readyBit, presentBit))
                return false;
            switch_mmio_write32(host, 0x30, readyBit);
            auto *sector = bytes + block * kEmmcSector;
            for (uint32_t offset = 0; offset < kEmmcSector; offset += sizeof(uint32_t)) {
                uint32_t word;
                if (write) {
                    memcpy(&word, sector + offset, sizeof(word));
                    switch_mmio_write32(host, 0x20, word);
                } else {
                    word = switch_mmio_read32(host, 0x20);
                    memcpy(sector + offset, &word, sizeof(word));
                }
            }
        }
        return waitStatus(2) && (!write || ready());
    }

    static int readGpt(void *context, uint64_t lba, uint8_t *bytes)
    {
        auto &device = *static_cast<SwitchEmmcRoot *>(context);
        return lba >= device.capacity || !device.transferBlocks(17, static_cast<uint32_t>(lba), 1, bytes, false);
    }

    bool setup()
    {
        static switch_gpt_workspace scratch;
        auto *page = switch_mmio_map(kEmmcPage, 0x1000);
        if (!page)
            return false;
        host = page + kEmmcControllerOffset;
        if (!(switch_mmio_read16(host, 0x2c) & 4))
            return false;
        switch_mmio_write32(host, 0x38, 0);
        switch_mmio_write32(host, 0x34, 0x01ff8033);
        uint8_t bytes[kEmmcSector];
        if (!ready() || !transferBlocks(8, 0, 1, bytes, false))
            return false;
        // Require 512-byte user-area sectors, a disabled volatile write cache, and no active command queue.
        if ((bytes[179] & 7) || bytes[61] || bytes[33] || (bytes[15] & 1))
            return false;
        capacity = switchSdGptLe32(bytes + 212);
        uint32_t used = 0;
        if (switch_gpt_scan(readGpt, this, capacity, &scratch, &used))
            return false;
        SwitchSdWindow selected = {};
        for (uint32_t i = 0; i < used; ++i) {
            const auto &entry = scratch.used[i];
            if (memcmp(entry.type_guid, kEmmcRootType, sizeof(kEmmcRootType)))
                continue;
            if (selected.count || !entry.writable)
                return false;
            selected = {entry.first, entry.last - entry.first + 1};
        }
        if (!selected.count || readGpt(this, selected.first, bytes) || memcmp(bytes + 32, "NXSB", 4))
            return false;
        const uint32_t blockSize = switchSdGptLe32(bytes + 36);
        const uint64_t blocks = switchSdGptLe64(bytes + 40);
        if (blockSize != 4096 || !blocks || blocks > selected.count / (blockSize / kEmmcSector))
            return false;
        window = selected;
        return true;
    }

#if SWITCH_EMMC_DMA_READS
    void qualifyDmaReads(uint8_t *reference)
    {
        constexpr uint32_t sdmaSupport = 1u << 22;
        constexpr size_t length = kEmmcReadBatch * kEmmcSector;
        if (!(switch_mmio_read32(host, 0x40) & sdmaSupport) ||
            !window.contains(window.first, kEmmcReadBatch) ||
            !switch_dma_alloc(&readDma, length, 0x00000000fff80000ULL)) {
            IOLog("eMMC SDMA unavailable before qualification; using PIO\n");
            return;
        }
        if ((readDma.pa & (dmaBoundary - 1)) != 0) {
            switch_dma_free(&readDma);
            IOLog("eMMC SDMA buffer is not boundary aligned; using PIO\n");
            return;
        }
        const auto lba = static_cast<uint32_t>(window.first);
        if (!transferBlocks(18, lba, kEmmcReadBatch, reference, false))
            panic("eMMC SDMA qualification: reference PIO read failed");
        // A short DMA cannot compare equal even if the missing region is all zeros on disk.
        for (size_t i = 0; i < length; ++i)
            readDma.va[i] = static_cast<uint8_t>(~reference[i]);
        if (!transferBlocks(18, lba, kEmmcReadBatch, readDma.va, false, true))
            panic("eMMC SDMA qualification failed, host status %#x", switch_mmio_read32(host, 0x30));
        if (memcmp(reference, readDma.va, length))
            panic("eMMC SDMA qualification: DMA and PIO data differ");
        IOLog("eMMC SDMA qualification passed for %zu bytes; writes use PIO\n", length);
    }
#endif

    bool transfer(uint64_t lba, uint16_t count, bool write, uint8_t *bytes)
    {
        const uint16_t limit = write ? kEmmcWriteBatch : kEmmcReadBatch;
        if (failed || !count || count > limit || !window.contains(lba, count))
            return false;
        const uint16_t commandIndex = write ? (count > 1 ? 25 : 24) : (count > 1 ? 18 : 17);
#if SWITCH_EMMC_TIMING
        const uint64_t beganNs = switch_now_ns();
#endif
        bool dmaRead = false;
#if SWITCH_EMMC_DMA_READS
        dmaRead = !write && readDma.va;
#endif
        failed = !transferBlocks(commandIndex, static_cast<uint32_t>(lba), count, bytes, write, dmaRead);
#if SWITCH_EMMC_TIMING
        KDBG(write ? kEmmcWriteTransferKdbg : kEmmcReadTransferKdbg, (switch_now_ns() - beganNs) / 1000,
             count, lba, failed ? 0 : (dmaRead ? 2 : 1));
#endif
        return !failed;
    }
};
}  // namespace

extern "C" void switch_emmc_boot_marker(unsigned row, const char *message);
