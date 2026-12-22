// SPDX-License-Identifier: BSD-2-Clause-Patent
// Battery and charger status for Xiaomi Redmi Pad SE (xun, SM6225 "khaje", nopmi):
//   - Fuel gauge: SinoWealth SH366101 @ I2C 0x55 on QUPv3 SE2 (0x04a88000, GPIO6/GPIO7)
//   - Charger:    Southchip SC89890H (bq2589x-compatible) @ I2C 0x6a on QUPv3 SE1 (0x04a84000, GPIO4/GPIO5)
// Reuses Qualcomm GENI I2C state machine (GeniI2c.c / GeniI2c.h) from UniXNU/UniXNU-sheng.
// Exposes an IOPMPowerSource service so iPadOS powerd updates the status bar, Lock Screen, and Settings > Battery.
// Boot arg: battery=1 (default on; battery=0 disables).
#include <IOKit/IOLib.h>
#include <IOKit/IOMemoryDescriptor.h>
#include <IOKit/IOPlatformExpert.h>
#include <IOKit/IOTimerEventSource.h>
#include <IOKit/IOWorkLoop.h>
#include <IOKit/pwr_mgt/IOPMPowerSource.h>
#include <IOKit/pwr_mgt/IOPM.h>
#include <libkern/c++/OSBoolean.h>
#include <libkern/c++/OSDictionary.h>
#include <libkern/c++/OSNumber.h>
#include <libkern/c++/OSSharedPtr.h>
#include <libkern/c++/OSSymbol.h>
#include <kern/thread.h>
#include <pexpert/pexpert.h>

extern "C" {
#include "GeniI2c.h"
#include "TouchBoard.h"
}

extern "C" {
// [0] stage (1 mapped, 2 fg ready, 3 first read ok, 4 published; negative on error)
// [1] soc %, [2] voltage mV, [3] current mA, [4] temp 0.1C, [5] flags (bit0 ext, bit1 chg, bit2 full)
// [6] polls, [7] errors, [8] se2 proto/ifdis/clk, [9] se2 scl, [10] cycles, [11] sc89890h reg0b
volatile int32_t xun_battery_stats[12];
}

namespace {

constexpr uint64_t kSe1I2cBase = 0x04a84000ULL;
constexpr uint64_t kSe2I2cBase = 0x04a88000ULL;
constexpr uint64_t kSeSize = 0x4000ULL;
constexpr uint8_t kSh366101Addr = 0x55u;
constexpr uint8_t kSc89890hAddr = 0x6au;

constexpr uint32_t kVoteWrap0S1 = (1u << 11);
constexpr uint32_t kVoteWrap0S2 = (1u << 12);
constexpr uint32_t kVoteI2cAll =
    TB_VOTE_WRAP0_CORE_2X | TB_VOTE_WRAP0_CORE | TB_VOTE_WRAP0_M_AHB | TB_VOTE_WRAP0_S_AHB | kVoteWrap0S1 | kVoteWrap0S2;

// SH366101 SBS registers (verified against xun Linux driver sh366101.c)
constexpr uint8_t kRegVoltage = 0x04u;
constexpr uint8_t kRegStatus = 0x06u;
constexpr uint8_t kRegRmc = 0x0cu;
constexpr uint8_t kRegFcc = 0x0eu;
constexpr uint8_t kRegCurrent = 0x10u;
constexpr uint8_t kRegCycles = 0x1au;
constexpr uint8_t kRegSoc = 0x1cu;
constexpr uint8_t kRegTemp = 0x1eu;
constexpr uint16_t kStatusFc = 0x4000u;

// SC89890H / bq2589x system status register
constexpr uint8_t kChgReg0B = 0x0bu;

constexpr uint32_t kPollIntervalMs = 10000u;

struct Region {
    OSSharedPtr<IOMemoryMap> keep;
    uintptr_t va = 0;
};

bool mapRegion(uint64_t phys, uint64_t length, Region &region) {
    IODeviceMemory *memory = IODeviceMemory::withRange(phys, length);
    if (!memory) return false;
    region.keep = OSSharedPtr<IOMemoryMap>(memory->map(kIOMapAnywhere | kIOMapInhibitCache), OSNoRetain);
    memory->release();
    region.va = region.keep ? static_cast<uintptr_t>(region.keep->getVirtualAddress()) : 0;
    return region.va != 0;
}

uint32_t rd32(uintptr_t base, uint32_t reg) {
    return *reinterpret_cast<volatile uint32_t *>(base + reg);
}

void wr32(uintptr_t base, uint32_t reg, uint32_t value) {
    *reinterpret_cast<volatile uint32_t *>(base + reg) = value;
    __asm__ volatile("dsb sy" ::: "memory");
}

uint32_t geniRd(void *ctx, uint32_t reg) { return rd32(reinterpret_cast<uintptr_t>(ctx), reg); }
void geniWr(void *ctx, uint32_t reg, uint32_t value) { wr32(reinterpret_cast<uintptr_t>(ctx), reg, value); }
void geniDelayUs(unsigned us) { IODelay(us); }

bool initGeniBus(uintptr_t seVa, uint8_t addr, GeniI2c &bus, bool recordDiag) {
    const uint32_t fw = rd32(seVa, GENI_FW_REVISION);
    const uint32_t ifd = rd32(seVa, GENI_IF_DISABLE);
    // If bootloader left SE clock or SCL counters unconfigured, apply standard SM6225 19.2 MHz -> 100 kHz I2C timing.
    uint32_t clk = rd32(seVa, GENI_CLK_CFG);
    if (!(clk & 1u)) {
        wr32(seVa, GENI_CLK_CFG, (7u << 4) | 1u);
        clk = rd32(seVa, GENI_CLK_CFG);
    }
    uint32_t scl = rd32(seVa, GENI_SCL_COUNTERS);
    if (!scl) {
        wr32(seVa, GENI_SCL_COUNTERS, (10u << 20) | (11u << 10) | 26u);
        scl = rd32(seVa, GENI_SCL_COUNTERS);
    }
    if (recordDiag) {
        xun_battery_stats[8] = static_cast<int32_t>(((fw & 0xffffu) << 16) | ((ifd & 0xffu) << 8) | (clk & 0xffu));
        xun_battery_stats[9] = static_cast<int32_t>(scl);
    }
    GeniIo io = {geniRd, geniWr, reinterpret_cast<void *>(seVa)};
    uint32_t cfg = 0;
    if (geni_i2c_prepare(&bus, &io, addr, &cfg) != 0) {
        return false;
    }
    geni_i2c_recover(&bus, geniDelayUs);
    return true;
}

bool i2cReadBytes(GeniI2c &bus, uint8_t reg, uint32_t len, uint32_t *out) {
    if (!out || len == 0 || len > 4) return false;
    for (unsigned attempt = 0; attempt < 3; ++attempt) {
        if (geni_i2c_start_read_bytes(&bus, &reg, 1u, len) != 0) {
            geni_i2c_recover(&bus, geniDelayUs);
            IODelay(200);
            continue;
        }
        int res = GeniPending;
        for (unsigned wait = 0; wait < 500; ++wait) {
            res = geni_i2c_poll(&bus);
            if (res != GeniPending) break;
            IODelay(20);
        }
        if (res == GeniDone) {
            *out = bus.rx;
            return true;
        }
        geni_i2c_timeout(&bus);
        geni_i2c_recover(&bus, geniDelayUs);
        IODelay(200);
    }
    return false;
}

bool readWord(GeniI2c &bus, uint8_t reg, uint16_t *out) {
    uint32_t raw = 0;
    if (!i2cReadBytes(bus, reg, 2u, &raw)) return false;
    *out = static_cast<uint16_t>(raw & 0xffffu);
    return true;
}

bool readByte(GeniI2c &bus, uint8_t reg, uint8_t *out) {
    uint32_t raw = 0;
    if (!i2cReadBytes(bus, reg, 1u, &raw)) return false;
    *out = static_cast<uint8_t>(raw & 0xffu);
    return true;
}

}  // namespace

class XunBattery : public IOPMPowerSource {
    OSDeclareDefaultStructors(XunBattery)

    IOWorkLoop *workLoop = nullptr;
    IOTimerEventSource *pollTimer = nullptr;
    Region gccVote, tlmm, se1, se2;
    GeniI2c fgBus = {};
    GeniI2c chgBus = {};
    bool fgReady = false;
    bool chgReady = false;
    bool published = false;

public:
    bool start(IOService *provider) override;
    void stop(IOService *provider) override;
    void free() override;

private:
    bool initHardware();
    void pollOnce();
    static void onTimer(OSObject *owner, IOTimerEventSource *sender);
};

OSDefineMetaClassAndStructors(XunBattery, IOPMPowerSource)

bool XunBattery::initHardware() {
    if (!mapRegion(TB_GCC_BASE + (TB_GCC_VOTE_ENABLE & ~0xfffu), 0x1000u, gccVote) ||
        !mapRegion(TB_TLMM_BASE + 0x4000u, 0x4000u, tlmm) ||
        !mapRegion(kSe2I2cBase, kSeSize, se2)) {
        xun_battery_stats[0] = -2;
        return false;
    }
    const bool hasSe1 = mapRegion(kSe1I2cBase, kSeSize, se1);

    // Vote QUPv3 wrapper + SE1 + SE2 clocks on.
    const uint32_t voteOff = TB_GCC_VOTE_ENABLE & 0xfffu;
    wr32(gccVote.va, voteOff, rd32(gccVote.va, voteOff) | kVoteI2cAll);
    IODelay(100);

    // Ensure GPIO4..7 are muxed to QUP1/QUP2 I2C (func 1, 2 mA drive, no pull).
    for (unsigned g = 0; g < 4; ++g) {
        const uint32_t ctlOff = g * TB_GPIO_STRIDE;
        const uint32_t cur = rd32(tlmm.va, ctlOff);
        if (((cur >> 2) & 0xfu) != 1u) {
            wr32(tlmm.va, ctlOff, tb_pin_cfg(1u, 0u, TB_PULL_NONE));
        }
    }
    IODelay(100);

    xun_battery_stats[0] = 1;
    fgReady = initGeniBus(se2.va, kSh366101Addr, fgBus, true);
    if (!fgReady) {
        xun_battery_stats[0] = -3;
        return false;
    }
    if (hasSe1) {
        chgReady = initGeniBus(se1.va, kSc89890hAddr, chgBus, false);
    }
    xun_battery_stats[0] = 2;
    return true;
}

void XunBattery::pollOnce() {
    if (!fgReady) return;
    xun_battery_stats[6] = xun_battery_stats[6] + 1;

    uint16_t soc = 0, mv = 0, status = 0, rmc = 0, fcc = 0, cycles = 0, tempK = 0, currRaw = 0;
    const bool okSoc = readWord(fgBus, kRegSoc, &soc) && soc <= 100u;
    const bool okMv = readWord(fgBus, kRegVoltage, &mv) && mv >= 2500u && mv <= 5000u;
    if (!okSoc && !okMv) {
        xun_battery_stats[7] = xun_battery_stats[7] + 1;
        return;
    }

    const bool okSt = readWord(fgBus, kRegStatus, &status);
    const bool okCurr = readWord(fgBus, kRegCurrent, &currRaw);
    const bool okRmc = readWord(fgBus, kRegRmc, &rmc);
    const bool okFcc = readWord(fgBus, kRegFcc, &fcc);
    const bool okCyc = readWord(fgBus, kRegCycles, &cycles);
    const bool okTemp = readWord(fgBus, kRegTemp, &tempK);

    const int32_t currentMa = okCurr ? static_cast<int16_t>(currRaw) : 0;
    const int32_t tempDc = okTemp ? (static_cast<int32_t>(tempK) - 2731) : 250;

    bool external = false;
    bool chgActive = false;
    uint8_t reg0b = 0;
    if (chgReady && readByte(chgBus, kChgReg0B, &reg0b)) {
        xun_battery_stats[11] = reg0b;
        external = ((reg0b >> 2) & 1u) != 0u;
        const unsigned chrgStat = (reg0b >> 3) & 3u;
        chgActive = (chrgStat == 1u || chrgStat == 2u);
    } else if (okCurr && currentMa > 20) {
        external = true;
        chgActive = true;
    }

    const bool full = (okSt && (status & kStatusFc)) || (external && okSoc && soc >= 99u);
    const bool isCharging = !full && (chgActive || (external && currentMa > 0));

    setBatteryInstalled(true);
    setExternalConnected(external);
    setExternalChargeCapable(external);
    setIsCharging(isCharging);
    setProperty("AppleRawExternalConnected", external ? kOSBooleanTrue : kOSBooleanFalse);
    setProperty("FullyCharged", full ? kOSBooleanTrue : kOSBooleanFalse);
    if (OSDictionary *adapter = OSDictionary::withCapacity(4)) {
        const uint32_t fam = external ? 0xe000400au : 0u;  // kIOPSPowerAdapterFamilyUSB
        if (OSNumber *n = OSNumber::withNumber(fam, 32)) {
            adapter->setObject(kIOPMPSAdapterDetailsFamilyKey, n);
            n->release();
        }
        if (external) {
            if (OSNumber *n = OSNumber::withNumber(10ULL, 32)) { adapter->setObject(kIOPMPSAdapterDetailsWattsKey, n); n->release(); }
            if (OSNumber *n = OSNumber::withNumber(5000ULL, 32)) { adapter->setObject(kIOPMPSAdapterDetailsVoltage, n); n->release(); }
            if (OSNumber *n = OSNumber::withNumber(2000ULL, 32)) { adapter->setObject(kIOPMPSAdapterDetailsAmperageKey, n); n->release(); }
        }
        if (const OSSymbol *key = OSSymbol::withCString(kIOPMPSAdapterDetailsKey)) {
            setPSProperty(key, adapter);
            key->release();
        }
        adapter->release();
    }
    if (okSoc) {
        setCurrentCapacity(soc);
        setMaxCapacity(100u);
    }
    if (okMv) setVoltage(mv);
    if (okCurr) setAmperage(currentMa);
    if (okCyc) setCycleCount(cycles);
    if (okTemp) setProperty("Temperature", static_cast<unsigned long long>(tempK), 32);
    if (okRmc) setProperty("AppleRawCurrentCapacity", static_cast<unsigned long long>(rmc), 32);
    if (okFcc) setProperty("AppleRawMaxCapacity", static_cast<unsigned long long>(fcc), 32);
    setProperty("DesignCapacity", 8000ULL, 32);

    if (okSoc) xun_battery_stats[1] = soc;
    if (okMv) xun_battery_stats[2] = mv;
    if (okCurr) xun_battery_stats[3] = currentMa;
    if (okTemp) xun_battery_stats[4] = tempDc;
    xun_battery_stats[5] = (external ? 1 : 0) | (isCharging ? 2 : 0) | (full ? 4 : 0);
    if (okCyc) xun_battery_stats[10] = cycles;

    if (!published) {
        xun_battery_stats[0] = 3;
        published = true;
        registerService();
        xun_battery_stats[0] = 4;
    }
    updateStatus();
}

void XunBattery::onTimer(OSObject *owner, IOTimerEventSource *sender) {
    XunBattery *self = OSDynamicCast(XunBattery, owner);
    if (!self) return;
    self->pollOnce();
    if (sender) sender->setTimeoutMS(kPollIntervalMs);
}

bool XunBattery::start(IOService *provider) {
    if (!IOPMPowerSource::start(provider)) return false;
    if (!initHardware()) return false;
    workLoop = IOWorkLoop::workLoop();
    if (!workLoop) return false;
    pollTimer = IOTimerEventSource::timerEventSource(this, &XunBattery::onTimer);
    if (!pollTimer || workLoop->addEventSource(pollTimer) != kIOReturnSuccess) return false;
    pollOnce();
    pollTimer->setTimeoutMS(kPollIntervalMs);
    return true;
}

void XunBattery::stop(IOService *provider) {
    if (pollTimer) {
        pollTimer->cancelTimeout();
        if (workLoop) workLoop->removeEventSource(pollTimer);
    }
    IOPMPowerSource::stop(provider);
}

void XunBattery::free() {
    OSSafeReleaseNULL(pollTimer);
    OSSafeReleaseNULL(workLoop);
    IOPMPowerSource::free();
}

namespace {
void batteryStartThread(void *, wait_result_t) {
    thread_set_thread_name(current_thread(), "xun-battery");
    IOService *platform = IOService::getPlatform();
    if (!platform) {
        xun_battery_stats[0] = -1;
        return;
    }
    XunBattery *battery = OSTypeAlloc(XunBattery);
    if (!battery || !battery->init() || !battery->attach(platform)) {
        if (battery) battery->release();
        xun_battery_stats[0] = -1;
        return;
    }
    if (!battery->start(platform)) {
        battery->detach(platform);
        battery->release();
        return;
    }
    battery->release();  // platform attachment holds the live service
}
}  // namespace

extern "C" void xun_battery_probe(void) {
    unsigned enabled = 1;
    PE_parse_boot_argn("battery", &enabled, sizeof enabled);
    if (!enabled || xun_battery_stats[0]) return;
    thread_t th = nullptr;
    if (kernel_thread_start(batteryStartThread, nullptr, &th) == KERN_SUCCESS) {
        thread_deallocate(th);
    } else {
        xun_battery_stats[0] = -12;
    }
}
