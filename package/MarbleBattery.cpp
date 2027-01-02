// SPDX-License-Identifier: BSD-2-Clause-Patent
// IOPMPowerSource backed by the device ADSP battery manager.
// Protocol callbacks queue responses onto the service work loop.
#include <IOKit/IOLib.h>
#include <IOKit/IOWorkLoop.h>
#include <IOKit/IOTimerEventSource.h>
#include <IOKit/IOInterruptEventSource.h>
#include <IOKit/IOPlatformExpert.h>
#include <IOKit/IOUserClient.h>
#include <IOKit/IOBufferMemoryDescriptor.h>
#include <sys/conf.h>
#include <sys/errno.h>
#include <sys/stat.h>
#include <sys/uio.h>
#include <miscfs/devfs/devfs.h>
#include <IOKit/pwr_mgt/IOPM.h>
#include <IOKit/pwr_mgt/IOPMPowerSource.h>
#include <IOKit/pwr_mgt/RootDomain.h>
#include <libkern/c++/OSBoolean.h>
#include <libkern/c++/OSDictionary.h>
#include <libkern/c++/OSNumber.h>
#include <libkern/c++/OSSymbol.h>
#include <pexpert/pexpert.h>
#include <kern/clock.h>
#include <libkern/crypto/sha2.h>
#include <sys/random.h>
#include "QcomUcsi.h"
#include "MarbleChargeSourcePolicy.h"
extern "C" {
bool native_runtime_usb_configured(void);
bool native_resident_usb_service_active(void);
void native_marble_usb_vbus(int);
#include "MarbleAdsp.h"
#include "MarbleBattmgr.h"
#include "MarbleChargeAuth.h"
}

extern "C" MarbleAdspChannel *marble_adsp_channel(const char *, uint32_t, uint32_t, int, const MarbleAdspClient *, void *) __attribute__((weak_import));
extern "C" void native_marble_touch_report(char *, unsigned) __attribute__((weak_import));
extern "C" int marble_adsp_send(MarbleAdspChannel *, const void *, uint32_t) __attribute__((weak_import));
// [0] stage (1 class up, 2 channel registered, 3 channel up, 4 published; negative: the step that failed), [1] percent, [2] mV,
// [3] mA, [4] governor centi-C (5000 if unavailable), [5] flags (bit 0 present, 1 external, 2 charging, 3 full, 4 notifications enabled, 5 thermal sample valid), [6] refresh
// cycles, [7] answers, [8] timeouts | errors << 16, [9] notifications, [10] USB type (raw), [11] full mAh, [12] design mAh,
// [13] cycles, [14] messages dropped (ring full) | ignored << 16, [15] send refusals
extern "C" {extern volatile int32_t native_battery_stats[16];}
extern "C" {volatile int32_t native_battery_raw[10], native_charger_stats[16];}
extern "C" {volatile uint32_t marble_charge_source_stats_v2[20];}

extern "C" {
volatile int32_t native_charger_auth_stats[32];
volatile int32_t marble_charge_history[256][16];
volatile uint32_t marble_charge_sequence;
}
namespace {
// Same libkern hooks as UniXNU-fuxi 45cac2ea, ShengBattery.cpp.
uint64_t chargeNowMs() { uint64_t ns; absolutetime_to_nanoseconds(mach_absolute_time(), &ns); return ns / 1000000; }
void chargeRandom(void *bytes, uint32_t count) { read_random(bytes, count); }
void chargeHmac(const uint8_t *key, uint32_t keyBytes, const uint8_t *message, uint32_t bytes, uint8_t digest[32]) {
    uint8_t pad[64], inner[32];
    SHA256_CTX sha;
    for (unsigned i = 0; i < sizeof pad; ++i) pad[i] = (i < keyBytes ? key[i] : 0) ^ 0x36;
    SHA256_Init(&sha); SHA256_Update(&sha, pad, sizeof pad); SHA256_Update(&sha, message, bytes); SHA256_Final(inner, &sha);
    for (unsigned i = 0; i < sizeof pad; ++i) pad[i] ^= 0x36 ^ 0x5c;
    SHA256_Init(&sha); SHA256_Update(&sha, pad, sizeof pad); SHA256_Update(&sha, inner, sizeof inner); SHA256_Final(digest, &sha);
    bzero(pad, sizeof pad); bzero(inner, sizeof inner); bzero(&sha, sizeof sha);
}
const MarbleChargeCrypto kChargeCrypto = {chargeRandom, chargeHmac};
constexpr uint32_t kRequestMs = 2000, kRefreshMs = 15000, kSlowEvery = 10, kRing = 16, kMessage = QCOM_UCSI_MAX_MESSAGE;
uint32_t configuredSdpLimit() {
    // Resident mode keeps the firmware USB owner; XNU's device configuration
    // stays zero there. The battery manager also requires USB online and SDP
    // before applying this standard 500 mA host budget.
    return native_runtime_usb_configured() || native_resident_usb_service_active() ? 500000u : 0u;
}

// 22H384 gas-gauge reader: 32-byte shared header, followed by 24-byte
// records {signed current in mA, padding, timeval64}. Its configuration
// stores the circular-buffer capacity at byte 0x9c.
constexpr unsigned kGaugeCapacity = 128;
struct GaugeSample {
    int32_t current;
    uint32_t reserved;
    int64_t seconds;
    uint32_t microseconds, reserved2;
};
static_assert(sizeof(GaugeSample) == 24);
struct GaugeHeader {
    uint8_t format, reserved[3];
    uint32_t enabled;
    uint64_t reserved2[2];
    uint32_t producer, reserved3;
};
static_assert(sizeof(GaugeHeader) == 32);
IOBufferMemoryDescriptor *gaugeMemory;
IOSimpleLock *gaugeLock;
IOInterruptEventSource *gaugeInbox;
volatile uint32_t gaugeUsers, gaugeRefresh;
uint32_t panelBlank, panelChanged, chargerWake;
uint32_t gaugeProducer;
clock_sec_t gaugeLastSecond;
GaugeSample gaugeLatest;
bool gaugeLatestValid;
int gaugeMajor = -1;
void *gaugeNode;

bool initializeGaugeMemory() {
    IOSimpleLock *lock = IOSimpleLockAlloc();
    gaugeMemory = IOBufferMemoryDescriptor::inTaskWithOptions(kernel_task,
        kIODirectionInOut | kIOMemoryKernelUserShared, 4096, 4096);
    if (!lock || !gaugeMemory) {
        OSSafeReleaseNULL(gaugeMemory);
        if (lock) IOSimpleLockFree(lock);
        return false;
    }
    __atomic_store_n(&gaugeLock, lock, __ATOMIC_RELEASE);
    bzero(gaugeMemory->getBytesNoCopy(), 4096);
    static_cast<GaugeHeader *>(gaugeMemory->getBytesNoCopy())->format = 1;
    return true;
}

void gaugeLogging(bool enable) {
    IOSimpleLockLock(gaugeLock);
    uint32_t users = __atomic_load_n(&gaugeUsers, __ATOMIC_RELAXED);
    if (enable) ++users;
    else if (users) --users;
    __atomic_store_n(&gaugeUsers, users, __ATOMIC_RELEASE);
    static_cast<GaugeHeader *>(gaugeMemory->getBytesNoCopy())->enabled = users != 0;
    IOSimpleLockUnlock(gaugeLock);
    __atomic_store_n(&gaugeRefresh, 1u, __ATOMIC_RELEASE);
    if (gaugeInbox) gaugeInbox->interruptOccurred(nullptr, nullptr, 0);
}

int gaugeOpen(dev_t, int, int, struct proc *) { return 0; }
int gaugeClose(dev_t, int, int, struct proc *) { return 0; }
int gaugeRead(dev_t, struct uio *uio, int) {
    GaugeSample sample;
    IOSimpleLockLock(gaugeLock);
    const bool valid = gaugeLatestValid;
    sample = gaugeLatest;
    IOSimpleLockUnlock(gaugeLock);
    if (!valid) return EWOULDBLOCK;
    const off_t offset = uio_offset(uio);
    if (offset < 0) return EINVAL;
    if (offset >= off_t(sizeof(sample))) return 0;
    const size_t available = sizeof(sample) - size_t(offset);
    const size_t requested = size_t(uio_resid(uio));
    const size_t bytes = requested < available ? requested : available;
    return uiomove(reinterpret_cast<char *>(&sample) + offset, int(bytes), uio);
}
struct cdevsw gaugeCdev = {
    .d_open = gaugeOpen, .d_close = gaugeClose, .d_read = gaugeRead,
    .d_write = eno_rdwrt, .d_ioctl = eno_ioctl, .d_stop = eno_stop,
    .d_reset = eno_reset, .d_ttys = nullptr,
    .d_select = eno_select,
    .d_mmap = eno_mmap, .d_strategy = eno_strat,
    .d_reserved_1 = eno_getc, .d_reserved_2 = eno_putc, .d_type = 0
};

void publishGaugeNode() {
    if (gaugeNode) return;
    if (gaugeMajor < 0) gaugeMajor = cdevsw_add(-1, &gaugeCdev);
    if (gaugeMajor >= 0)
        gaugeNode = devfs_make_node(makedev(gaugeMajor, 0), DEVFS_CHAR,
            0, 0, 0444, "cu.gas-gauge");
}

void recordGaugeSample(const MarbleBatterySnapshot &sample,
                       clock_sec_t seconds, clock_usec_t microseconds) {
    const GaugeSample value = {sample.current_ma, 0, int64_t(seconds), microseconds, 0};
    IOSimpleLockLock(gaugeLock);
    gaugeLatest = value;
    gaugeLatestValid = true;
    if (__atomic_load_n(&gaugeUsers, __ATOMIC_RELAXED) &&
        (!gaugeProducer || seconds != gaugeLastSecond)) {
        auto *header = static_cast<GaugeHeader *>(gaugeMemory->getBytesNoCopy());
        auto *records = reinterpret_cast<GaugeSample *>(header + 1);
        records[gaugeProducer % kGaugeCapacity] = value;
        gaugeLastSecond = seconds;
        ++gaugeProducer;
        __atomic_store_n(&header->producer, gaugeProducer, __ATOMIC_RELEASE);
    }
    IOSimpleLockUnlock(gaugeLock);
}
}

// 22H384 PLGasGaugeAgent opens AppleHDQGasGaugeControl with type 0 and
// calls scalar method 8 with one register address. Its power sample reads
// voltage (0x08, mV) and signed average current (0x14, mA).
class AppleHDQGasGaugeControlUserClient : public IOUserClient {
    OSDeclareDefaultStructors(AppleHDQGasGaugeControlUserClient)
    bool logging = false;
public:
    IOReturn clientClose() override {
        if (logging) { gaugeLogging(false); logging = false; }
        terminate();
        return kIOReturnSuccess;
    }
    void free() override {
        if (logging) gaugeLogging(false);
        IOUserClient::free();
    }
    IOReturn clientMemoryForType(UInt32 type, IOOptionBits *options,
                                IOMemoryDescriptor **memory) override {
        if (type != 0) return kIOReturnUnsupported;
        if (!gaugeMemory) return kIOReturnNotReady;
        *options = 0;
        gaugeMemory->retain();
        *memory = gaugeMemory;
        return kIOReturnSuccess;
    }
    IOReturn externalMethod(uint32_t selector, IOExternalMethodArguments *args,
                           IOExternalMethodDispatch *, OSObject *, void *) override {
        if (!args) return kIOReturnBadArgument;
        if (selector == 2) {
            if (args->scalarInputCount || args->scalarOutputCount ||
                args->structureInputSize || !args->structureOutput ||
                args->structureOutputSize < 0x160) return kIOReturnBadArgument;
            bzero(args->structureOutput, 0x160);
            static_cast<uint32_t *>(args->structureOutput)[0x9c / 4] = kGaugeCapacity;
            args->structureOutputSize = 0x160;
            return kIOReturnSuccess;
        }
        if (selector == 3) {
            if (args->scalarInputCount != 1 || args->scalarOutputCount ||
                args->structureInputSize || args->structureOutputSize)
                return kIOReturnBadArgument;
            const bool enable = args->scalarInput[0] != 0;
            if (enable != logging) { gaugeLogging(enable); logging = enable; }
            return kIOReturnSuccess;
        }
        if (selector != 8) return kIOReturnUnsupported;
        if (!args || args->scalarInputCount != 1 || args->scalarOutputCount != 1 ||
            !args->scalarInput || !args->scalarOutput || args->structureInputSize ||
            args->structureOutputSize) return kIOReturnBadArgument;
        const uint64_t reg = args->scalarInput[0];
        const char *key = reg == 0x08 ? "Voltage" : reg == 0x14 ? "InstantAmperage" : nullptr;
        if (!key) return kIOReturnUnsupported;
        IOService *source = getProvider();
        if (!source) return kIOReturnNotAttached;
        OSObject *value = source->copyProperty(key);
        OSNumber *measurement = OSDynamicCast(OSNumber, value);
        if (!measurement) { OSSafeReleaseNULL(value); return kIOReturnNotReady; }
        const int32_t reading = (int32_t)measurement->unsigned32BitValue();
        args->scalarOutput[0] = (uint16_t)reading;
        value->release();
        return kIOReturnSuccess;
    }
};
OSDefineMetaClassAndStructors(AppleHDQGasGaugeControlUserClient, IOUserClient)

// The display thread only posts an edge. GLINK transactions stay serialized
// on the battery work loop, including during a cable or authentication change.
// Clear the AP-visible battery state after a GLINK reset: connection, charge
// and capacity must not stay latched from the last sample.
extern "C" void marble_battery_clear_lost(volatile int32_t stats[16])
{
    stats[1] = 0;   // percent
    stats[2] = 0;   // mV
    stats[3] = 0;   // mA
    stats[5] = 0;   // present/external/charging/full/thermal-valid flags
    stats[10] = -1; // USB type unknown
}

extern "C" void native_marble_battery_mark_wake(void) {
    // Lock-free: safe from ml_arm_sleep() while IRQs are masked and CPUs parked.
    __atomic_store_n(&chargerWake, 1u, __ATOMIC_RELEASE);
}

extern "C" void native_marble_battery_wake(void) {
    __atomic_store_n(&chargerWake, 1u, __ATOMIC_RELEASE);
    IOSimpleLock *lock = __atomic_load_n(&gaugeLock, __ATOMIC_ACQUIRE);
    if (!lock) return;
    IOSimpleLockLock(lock);
    IOInterruptEventSource *source = gaugeInbox;
    if (source) source->retain();
    IOSimpleLockUnlock(lock);
    if (source) {
        source->interruptOccurred(nullptr, nullptr, 0);
        source->release();
    }
}

extern "C" void marble_battery_display_power(bool on) {
    if (__atomic_exchange_n(&panelBlank, unsigned(!on), __ATOMIC_ACQ_REL) == unsigned(!on)) return;
    __atomic_store_n(&panelChanged, 1u, __ATOMIC_RELEASE);
    IOSimpleLock *lock = __atomic_load_n(&gaugeLock, __ATOMIC_ACQUIRE);
    if (!lock) return;
    IOSimpleLockLock(lock);
    IOInterruptEventSource *source = gaugeInbox;
    if (source) source->retain();
    IOSimpleLockUnlock(lock);
    if (source) {
        source->interruptOccurred(nullptr, nullptr, 0);
        source->release();
    }
}

extern "C" uint32_t marble_slpi_stats[128];
extern "C" char marble_slpi_channels[96];
extern "C" volatile int32_t native_adsp_stats[16], native_qrtr_stats[16];
extern "C" volatile int32_t native_slpi_stats[16], native_ssc_stats[16], native_ssc_samples[35];
extern "C" int32_t native_slpi_survey[2][10];
extern "C" char native_adsp_text[96], native_qrtr_text[96];
extern "C" void marble_cpu_idle_snapshot(uint64_t *);
extern "C" volatile uint32_t marble_pickup_stats[8];
extern "C" void marble_sensor_hid_stats(unsigned *out) __attribute__((weak_import));
extern "C" void marble_hud_report(char *, unsigned) __attribute__((weak_import));
extern "C" void marble_vrr_report(char *, unsigned) __attribute__((weak_import));
extern "C" void marble_cpu_report(char *, unsigned) __attribute__((weak_import));
extern "C" bool native_gop_scanout_is_parked(void) __attribute__((weak_import));
extern "C" volatile uint32_t marble_motion_panel[12] __attribute__((weak_import));
class MarbleBattery : public IOPMPowerSource {
    OSDeclareDefaultStructors(MarbleBattery)
    IOWorkLoop *loop = nullptr;
    IOTimerEventSource *request = nullptr, *refresh = nullptr;
    IOTimerEventSource *gaugeTimer = nullptr;
    IOTimerEventSource *hudPowerTimer = nullptr;
    IOTimerEventSource *ucsiTimer = nullptr, *authTimer = nullptr;
    MarbleChargeAuth auth{};
    uint32_t authGeneration = 0;
    bool miPps = false;
    uint64_t nextLimitMs = 0, monitorReadMs = 0;
    uint32_t lastLimitUa = 0;
    bool wallPd() const {
        return ucsi.status_valid && ucsi.connected && !ucsi.power_dir &&
               ucsi.power_op_mode == kUcsiPwrOpModePd && !native_runtime_usb_configured() &&
               !(ucsi.usb && ucsi.partner == kUcsiPartnerDfp);
    }
    void observeCharge() {
        const uint32_t required = (1u << BmUsbOnline) | (1u << BmRealType) | (1u << BmTemperature) |
                                  (1u << BmPresent) | (1u << BmUsbAdapter);
        const bool wall = wallPd() && (bm.completed_valid & required) == required &&
            bm.value[BmUsbOnline] == 1 && bm.value[BmPresent] == 1 &&
            bm.value[BmUsbAdapter] != 1 && bm.value[BmUsbAdapter] != 3 &&
            bm.value[BmTemperature] >= 1000 && bm.value[BmTemperature] < 4000;
        marble_charge_auth_observe(&auth, wall, wall ? bm.value[BmRealType] : 0, chargeNowMs());
    }
    static void authAction(OSObject *owner, IOTimerEventSource *) {
        auto *self = OSDynamicCast(MarbleBattery, owner);
        if (self && self->wasUp) self->pump();
    }
    bool hudFastPoll = false;
    QcomUcsi ucsi = {};
    uint8_t ucsiOutput[QCOM_UCSI_MAX_MESSAGE];
    IOInterruptEventSource *inbox = nullptr;
    IOSimpleLock *ringLock = nullptr;
    struct {uint32_t length; uint8_t data[kMessage];} ring[kRing];
    uint32_t ringHead = 0, ringCount = 0;
    enum { ChannelUp = 1, ChannelLost = 2 };
    volatile uint32_t channelEvents = 0;
    bool wasUp = false, published = false;
    bool rootDomainAcKnown = false, rootDomainAcConnected = false;
    uint32_t refreshes = 0;
    MarbleBattmgr bm;
    uint32_t sdpLimit = 0;
    MarbleAdspChannel *channel = nullptr;

    void publishCable() {
        if (ucsi.status_valid) {
            native_marble_usb_vbus(ucsi.connected && ucsi.usb && ucsi.partner==kUcsiPartnerDfp);
            return;
        }
        if (!(bm.valid & (1u << BmUsbOnline))) return;
        if (!bm.value[BmUsbOnline]) {
            native_marble_usb_vbus(0);
            return;
        }
        // In a GLINK outage, use the reported BC1.2 port type. Power alone
        // cannot distinguish a host from a dedicated charger.
        const int port = (bm.valid & (1u << BmUsbAdapter)) ? bm.value[BmUsbAdapter] :
                         (bm.valid & (1u << BmUsbType)) ? bm.value[BmUsbType] : 0;
        if (port==1 || port==3) native_marble_usb_vbus(1);
        else if (port==2) native_marble_usb_vbus(0);
    }
    void sendUcsi(unsigned bytes) {
        if (bytes) {
            const int error=marble_adsp_send(channel,ucsiOutput,bytes);
            ucsiTimer->setTimeoutMS(error ? kUcsiPollMs : 500);
        } else if (ucsi.polling) ucsiTimer->setTimeoutMS(kUcsiPollMs);
        else if (ucsi.state==kUcsiReady || ucsi.state==kUcsiFailed) ucsiTimer->cancelTimeout();
        publishCable();
        updateChargeSource();
        if (authGeneration != ucsi.connection_generation || (auth.online && !wallPd())) {
            authGeneration = ucsi.connection_generation;
            nextLimitMs = 0;
            lastLimitUa = 0;
            marble_charge_auth_reconnect(&auth, chargeNowMs());
            authTimer->cancelTimeout();
            marble_battmgr_refresh(&bm, 0);
        }
        if (bm.limit_due || auth.closing || bm.cursor < BmFields) pump();
    }
    void updateChargeSource() {
        const uint32_t configured=configuredSdpLimit();
        const MarbleChargeSourcePolicy p=marble_charge_source_policy(ucsi.status_valid,ucsi.status,configured);
        marble_battmgr_source_budget(&bm,p.known,p.firmware_owned,p.budget_ua);
        const uint32_t values[]={p.known,ucsi.status,p.mode,(ucsi.status>>20)&1u,p.budget_ua,
            bm.limit_due?bm.limit_due:bm.limit_in_flight,p.firmware_owned,
            uint32_t(bm.value[BmUsbMax]),uint32_t(bm.value[BmUsbLimit]),configured,
            ucsi.errors,uint32_t(ucsi.state),ucsi.request_data_object,
            uint32_t(bm.value[BmUsbType]),uint32_t(bm.value[BmUsbAdapter]),bm.valid|(bm.source_voltage_fault?0x80000000u:0u),
            uint32_t(bm.value[BmUsbTypecCompliant]),bm.source_voltage_fault,
            uint32_t((bm.valid>>BmUsbTypecCompliant)&1u),ucsi.cci};
        for(unsigned i=0;i<20;++i)marble_charge_source_stats_v2[i]=values[i];
    }
    static void ucsiAction(OSObject *owner,IOTimerEventSource *) {
        auto *self=OSDynamicCast(MarbleBattery,owner);
        if (self && self->wasUp) {
            auto &u=self->ucsi;
            self->sendUcsi(u.polling ? ucsi_tick(&u,self->ucsiOutput)
                                     : ucsi_reply_timeout(&u,self->ucsiOutput));
        }
    }

    static void dspState(void *context, int up) {
        MarbleBattery *self = static_cast<MarbleBattery *>(context);
        // Preserve a loss even when reconnect precedes the inbox callback.
        if (up) __atomic_fetch_or(&self->channelEvents, ChannelUp, __ATOMIC_RELEASE);
        else {
            IOSimpleLockLock(self->ringLock);
            self->ringCount = 0;
            __atomic_store_n(&self->channelEvents, ChannelLost, __ATOMIC_RELEASE);
            IOSimpleLockUnlock(self->ringLock);
        }
        self->inbox->interruptOccurred(nullptr, nullptr, 0);
    }
    static void dspReceive(void *context, const uint8_t *data, uint32_t length) {
        MarbleBattery *self = static_cast<MarbleBattery *>(context);
        IOSimpleLockLock(self->ringLock);
        if (self->ringCount < kRing && length <= kMessage) {
            auto &slot = self->ring[(self->ringHead + self->ringCount) % kRing];
            memcpy(slot.data, data, length);
            slot.length = length;
            self->ringCount++;
        } else {
            native_battery_stats[14] = native_battery_stats[14] + 1;
        }
        IOSimpleLockUnlock(self->ringLock);
        self->inbox->interruptOccurred(nullptr, nullptr, 0);
    }

    void pump() {
        if (auth.pending || bm.in_flight || bm.limit_in_flight || bm.monitor_flight) return;
        bm.sdp_limit_ua = configuredSdpLimit();
        // Early boot notifications can arrive 15 ms apart. Don't spend all
        // three attempts before the connector settles, or install a stale SDP
        // vote during PPM_RESET. A downward correction never waits.
        if ((!bm.sdp_limit_ua && bm.limit_port == 1) ||
            (!ucsi.status_valid && ucsi.state != kUcsiFailed) ||
            (bm.limit_due >= lastLimitUa && chargeNowMs() < nextLimitMs))
            bm.limit_due = 0;
        uint8_t out[MARBLE_CHARGE_REQUEST_BYTES];
        uint32_t n = marble_battmgr_next(&bm, out);
        if (!n) {
            const uint64_t now = chargeNowMs();
            if (auth.online && !wallPd()) marble_charge_auth_reconnect(&auth, now);
            if (auth.state == ChargeHostRole && now >= auth.due_ms) {
                ucsi_set_usb_host_attached(&ucsi, !wallPd());
                auth.host_ready = ucsi_data_host(&ucsi);
                if (!auth.host_ready) {
                    const uint32_t bytes = ucsi_request_data_host(&ucsi, ucsiOutput);
                    if (bytes) sendUcsi(bytes);
                }
            }
            n = marble_charge_auth_next(&auth, now, out);
            if (!n) {
                const uint32_t ms = marble_charge_auth_wait_ms(&auth, now);
                if (ms) authTimer->setTimeoutMS(ms);
                return;
            }
        }
        if (bm.limit_in_flight) {
            lastLimitUa = bm.limit_in_flight;
            nextLimitMs = chargeNowMs() + 2000;
        }
        if (marble_adsp_send(channel, out, n)) native_battery_stats[15] = native_battery_stats[15] + 1;  // the timer skips the field
        request->setTimeoutMS(kRequestMs);
    }
    void number(const char *key, int64_t value, unsigned bits = 32) {
        const OSSymbol *symbol = OSSymbol::withCString(key);
        OSNumber *n = OSNumber::withNumber((unsigned long long)value, bits);
        if (symbol && n) setPSProperty(symbol, n);
        OSSafeReleaseNULL(n); OSSafeReleaseNULL(symbol);
    }
    void flag(const char *key, bool value) {
        const OSSymbol *symbol = OSSymbol::withCString(key);
        if (symbol) setPSProperty(symbol, value ? kOSBooleanTrue : kOSBooleanFalse);
        OSSafeReleaseNULL(symbol);
    }
    void recordRaw() {
        updateChargeSource();
        const int fields[] = {BmCapacity, BmVoltage, BmCurrent, BmTemperature, BmCharge, BmFull, BmDesign};
        for (unsigned i=0; i<7; ++i) native_battery_raw[i]=(bm.valid >> fields[i]) & 1 ? bm.value[fields[i]] : -999999;
        native_battery_raw[7]=(int32_t)bm.valid;
        native_battery_raw[8]=bm.last_timeout;
        const int fieldsCharger[] = {BmUsbOnline, BmUsbType, BmUsbAdapter, BmUsbLimit, BmUsbMax, BmUsbVoltage,
            BmUsbCurrent, BmStatus, BmChargeType, BmThermalLevel, BmChargeCurrent};
        for (unsigned i=0; i<11; ++i) native_charger_stats[i]=(bm.valid >> fieldsCharger[i]) & 1 ? bm.value[fieldsCharger[i]] : -1;
        native_charger_stats[11]=(int32_t)bm.limit_sets;
        native_charger_stats[12]=(int32_t)bm.limit_tries;
        native_charger_stats[13]=bm.limit_result;
    }
    const bool debugSamples = [] {
        unsigned enabled = 0;
        return PE_parse_boot_argn("marble-battery-log", &enabled, sizeof(enabled)) && enabled == 1;
    }();
    void publishThermal(const MarbleBatterySnapshot &s) {
        const bool valid = marble_battmgr_thermal_valid(&bm, &s);
        const int thermal = marble_battmgr_governor(&bm, &s, chargeNowMs() - monitorReadMs);
        if (!valid) native_battery_stats[5] = native_battery_stats[5] & ~32;
        native_battery_stats[4] = thermal;
        if (valid) native_battery_stats[5] = native_battery_stats[5] | 32;
        if (valid) number("Temperature", s.temperature);
        else {
            // updateStatus copies cached properties back into the registry.
            properties->removeObject("Temperature");
            removeProperty("Temperature");
        }
        flag("MarbleThermalValid", valid);
        number("MarbleThermalCentiC", !valid ? 0 : thermal, 64);
    }
    void publish() {
        MarbleBatterySnapshot s;
        marble_battmgr_snapshot(&bm, &s);
        publishThermal(s);
        recordRaw();
        clock_sec_t seconds = 0;
        clock_usec_t microseconds = 0;
        clock_get_calendar_microtime(&seconds, &microseconds);
        // Publish a measured capacity, including a measured zero. A failed
        // capacity request leaves the last published sample in IORegistry.
        if (!s.charge_known) return;
        setBatteryInstalled(s.present);
        if (s.external_known) {
            setExternalConnected(s.external);
            // powerd uses this physical connection state for charge-session
            // boundaries and its discharge-only percentage increase filter.
            flag("AppleRawExternalConnected", s.external);
            setExternalChargeCapable(s.external);
            if (!rootDomainAcKnown || rootDomainAcConnected != (s.external != 0)) {
                // IOPMrootDomain::acAdaptorConnected defaults true and only updates
                // through receivePowerNotification (IOPMPrivate.h: bits 16 and 18).
                constexpr UInt32 kAcSetValue = (1u << 16);
                constexpr UInt32 kAcSetConnected = (1u << 18);
                if (IOPMrootDomain *root = getPMRootDomain()) {
                    root->receivePowerNotification(kAcSetConnected | (s.external ? kAcSetValue : 0u));
                }
                rootDomainAcKnown = true;
                rootDomainAcConnected = (s.external != 0);
            }
        }
        if (s.external_known && s.status_known && (!s.external || s.fully_charged ||
                (bm.completed_valid & (1u << BmCurrent)))) {
            setIsCharging(s.charging);
            flag("FullyCharged", s.fully_charged);
        }
        setAtCriticalLevel(s.critical);
        setCurrentCapacity((unsigned)s.percent);
        setMaxCapacity(100);
        setVoltage((unsigned)(s.voltage_mv > 0 ? s.voltage_mv : 0));
        if (s.voltage_mv > 0) number("AppleRawBatteryVoltage", s.voltage_mv);
        setAmperage(s.current_ma);
        if (s.cycles >= 0 && (bm.valid & (1u << BmCycles))) setCycleCount((unsigned)s.cycles);
        setTimeRemaining(s.charging ? (s.time_to_full_min >= 0 ? s.time_to_full_min : 0xffff)
                                    : (s.time_to_empty_min >= 0 ? s.time_to_empty_min : 0xffff));
        // Signed 64-bit OSNumber matches AppleSmartBattery so negative discharge
        // currents are never misread as large unsigned 32-bit values.
        number("InstantAmperage", (int64_t)s.current_ma, 64);
        number("AverageCurrent", (int64_t)s.current_ma, 64);
        number("AbsoluteCapacity", s.percent);
        number("AvgTimeToEmpty", s.time_to_empty_min >= 0 ? s.time_to_empty_min : 0xffff);
        number("AvgTimeToFull", s.time_to_full_min >= 0 ? s.time_to_full_min : 0xffff);
        number("BestAdapterIndex", s.external ? 0 : -1);
        char statusText[320];
        snprintf(statusText, sizeof(statusText),
                 "enabled=%d type=%d gauge=%d pd_verified=%d fast=%d icl_ua=%d max_ua=%d request_ua=%u "
                 "state=%u result=%d generation=%u errors=%u timeouts=%u valid=0x%x",
                 int(miPps), bm.value[BmRealType], bm.value[BmAuthentic], bm.value[BmPdVerified],
                 bm.value[BmGaugeFast], bm.value[BmUsbLimit], bm.value[BmUsbMax], lastLimitUa,
                 auth.state, auth.result, auth.generation, auth.errors, auth.timeouts, bm.completed_valid);
        setProperty("MarbleChargeStatus", statusText);
        if ((bm.valid & (1u << BmGaugeSoh)) && bm.value[BmGaugeSoh] > 0 && bm.value[BmGaugeSoh] <= 100)
            number("MaximumCapacityPercent", bm.value[BmGaugeSoh]);
        // Keep the firmware UI SOC, raw gauge SOC and charge counter separate.
        // A successful property read alone does not prove that FG has advanced.
        number("MarblePanelBlankAck", bm.blank_acked);
        number("MarblePanelUpdates", bm.blank_updates);
        number("MarbleMonitorUpdates", bm.monitor_updates);
        number("MarbleMonitorErrors", bm.blank_failures + bm.monitor_failures);
        number("MarbleBatteryNotifications", bm.notifications);
        if (bm.monitor_updates) number("MarbleMonitorDeciC", bm.monitor_temp, 64);
        if (bm.completed_valid & (1u << BmCapacity)) number("MarbleCapacityCentiPct", bm.value[BmCapacity]);
        if (bm.completed_valid & (1u << BmCharge)) number("MarbleChargeCounterMAh", bm.value[BmCharge]);
        if (bm.completed_valid & (1u << BmGaugeRsoc)) number("MarbleGaugeRSOC", bm.value[BmGaugeRsoc]);
        if (bm.completed_valid & (1u << BmGaugeRemaining)) number("MarbleGaugeRemainingUAh", bm.value[BmGaugeRemaining]);
        if (bm.completed_valid & (1u << BmGaugeFull)) number("MarbleGaugeFullUAh", bm.value[BmGaugeFull]);
        const uint32_t powerFields = (1u << BmUsbVoltage) | (1u << BmUsbCurrent) | (1u << BmUsbOnline) |
                                     (1u << BmCurrent) | (1u << BmVoltage);
        const bool fresh = (bm.completed_valid & powerFields) == powerFields;
        flag("MarblePowerValid", fresh);
        if (fresh) {
            number("MarbleUSBInputMilliwatts", (int64_t)s.adapter_mv * s.adapter_ma / 1000);
            number("MarbleBatteryMilliwatts", (int64_t)s.voltage_mv * s.current_ma / 1000, 64);
        }
        // Preserve wall samples across the cable change back to resident USB.
        const uint32_t seq = marble_charge_sequence;
        const int32_t row[] = {int32_t(chargeNowMs()), s.percent, s.temperature, s.voltage_mv, s.current_ma,
            s.adapter_mv, s.adapter_ma, bm.value[BmUsbLimit], bm.value[BmRealType], bm.value[BmAuthentic],
            bm.value[BmPdVerified], bm.value[BmGaugeFast], int32_t(auth.state), auth.result,
            int32_t(ucsi.status), int32_t(bm.completed_valid)};
        for (unsigned i = 0; i < 16; ++i) marble_charge_history[seq % 256][i] = row[i];
        __atomic_store_n(&marble_charge_sequence, seq + 1, __ATOMIC_RELEASE);
        if ((bm.completed_valid & (1u << BmGaugeRemaining)) && bm.value[BmGaugeRemaining] >= 0 &&
            (bm.completed_valid & (1u << BmGaugeFull)) && bm.value[BmGaugeFull] > 0 &&
            bm.value[BmGaugeRemaining] <= bm.value[BmGaugeFull])
            number("AppleRawCurrentCapacity", bm.value[BmGaugeRemaining] / 1000);
        else if (bm.completed_valid & (1u << BmCharge)) number("AppleRawCurrentCapacity", s.raw_mah);
        if (s.full_mah > 0) {number("AppleRawMaxCapacity", s.full_mah); number("NominalChargeCapacity", s.full_mah);}
        if (s.design_mah > 0) number("DesignCapacity", s.design_mah);
        if (s.external_known) {
            OSDictionary *adapter = OSDictionary::withCapacity(6);
            if (adapter) {
                OSNumber *family = OSNumber::withNumber(s.adapter_family, 32);
                if (family) {adapter->setObject(kIOPMPSAdapterDetailsFamilyKey, family); family->release();}
                const unsigned tier = !s.external ? 0u : s.adapter_watts >= 15 ? 3u : s.adapter_watts >= 8 ? 2u : 1u;
                OSNumber *pt = OSNumber::withNumber((unsigned long long)tier, 32);
                if (pt) {adapter->setObject("AdapterPowerTier", pt); pt->release();}
                if (s.external) {
                    OSNumber *w = OSNumber::withNumber((unsigned long long)s.adapter_watts, 32), *mv = OSNumber::withNumber((unsigned long long)s.adapter_mv, 32),
                             *ma = OSNumber::withNumber((unsigned long long)s.adapter_ma, 32);
                    if (w) {adapter->setObject(kIOPMPSAdapterDetailsWattsKey, w); w->release();}
                    if (mv) {adapter->setObject(kIOPMPSAdapterDetailsVoltage, mv); mv->release();}
                    if (ma) {adapter->setObject(kIOPMPSAdapterDetailsAmperageKey, ma); ma->release();}
                }
                const OSSymbol *key = OSSymbol::withCString(kIOPMPSAdapterDetailsKey);
                if (key) setPSProperty(key, adapter);
                OSSafeReleaseNULL(key);
                adapter->release();
            }
            // powerd's BatteryChargingStateManager requires ChargerData.NotChargingReason
            // to update the active charging state (otherwise it skips updates and Settings
            // stays stuck on the last unplugged status).
            OSDictionary *charger = OSDictionary::withCapacity(4);
            if (charger) {
                OSNumber *ncr = OSNumber::withNumber(0ULL, 64);
                OSNumber *tlc = OSNumber::withNumber(0ULL, 32);
                OSNumber *cv = OSNumber::withNumber((unsigned long long)(s.charging && s.voltage_mv > 0 ? s.voltage_mv : 0), 32);
                OSNumber *cc = OSNumber::withNumber((unsigned long long)(s.charging && s.current_ma > 0 ? s.current_ma : 0), 32);
                if (ncr) {charger->setObject("NotChargingReason", ncr); ncr->release();}
                if (tlc) {charger->setObject("TimeChargingThermallyLimited", tlc); tlc->release();}
                if (cv) {charger->setObject("ChargingVoltage", cv); cv->release();}
                if (cc) {charger->setObject("ChargingCurrent", cc); cc->release();}
                const OSSymbol *ckey = OSSymbol::withCString("ChargerData");
                if (ckey) setPSProperty(ckey, charger);
                OSSafeReleaseNULL(ckey);
                charger->release();
            }
        }
        native_battery_stats[1] = s.percent; native_battery_stats[2] = s.voltage_mv; native_battery_stats[3] = s.current_ma;
        native_battery_stats[5] = (native_battery_stats[5] & 32) | s.present | s.external << 1 | s.charging << 2 | s.fully_charged << 3 | bm.enabled << 4;
        native_battery_stats[10] = (bm.valid >> BmUsbType) & 1 ? bm.value[BmUsbType] : -1;
        native_battery_stats[11] = s.full_mah; native_battery_stats[12] = s.design_mah; native_battery_stats[13] = s.cycles;
        // Match AppleSmartBattery's epoch-seconds read-completion properties.
        // The regular cycle reads the user-visible fields; a slow cycle also
        // reads full/design capacity and cycle count.
        number("UpdateTime", (int64_t)seconds, 64);
        number("UserVisiblePathUpdated", (int64_t)seconds, 64);
        const uint32_t fullFields = (1u << BmFull) | (1u << BmDesign) | (1u << BmCycles);
        if (!published) number("BootPathUpdated", (int64_t)seconds, 64);
        if ((bm.completed_valid & fullFields) == fullFields) {
            number("FullPathUpdated", (int64_t)seconds, 64);
        }
        if (!published) {
            // The properties are in place before anyone finds the service.
            publishGaugeNode();
            published = true;
            registerService();
            native_battery_stats[0] = 4;
        }
        updateStatus();
        // The live counters already contain this periodic sample.
        if (debugSamples)
            IOLog("MarbleBattery percent=%d mv=%d ma=%d temp=%d external=%d charging=%d valid=%x\n",
                  s.percent,s.voltage_mv,s.current_ma,s.temperature,s.external,s.charging,bm.valid);
    }
    void counters() {
        const int32_t info[] = {int32_t(auth.state), int32_t(auth.generation), auth.result, auth.last_result,
            int32_t(auth.gauge_verified), int32_t(auth.adapter_verified), int32_t(auth.pending), int32_t(auth.reads),
            int32_t(auth.writes), int32_t(auth.errors), int32_t(auth.timeouts), int32_t(auth.retries), auth.host_ready,
            int32_t(auth.diagnostic_valid), bm.value[BmRealType], bm.value[BmAuthentic], bm.value[BmPdVerified],
            bm.value[BmGaugeRemaining], bm.value[BmGaugeFull], bm.value[BmGaugeSoh], bm.value[BmGaugeRsoc],
            bm.value[BmGaugeFast], int32_t(miPps), int32_t(bm.completed_valid)};
        for (unsigned i = 0; i < sizeof(info)/sizeof(info[0]); ++i) native_charger_auth_stats[i] = info[i];
        native_battery_stats[6] = (int32_t)bm.cycles_done;
        native_battery_stats[7] = (int32_t)bm.responses;
        native_battery_stats[8] = (int32_t)(bm.timeouts | bm.errors << 16);
        native_battery_stats[9] = (int32_t)bm.notifications;
        native_battery_stats[14] = (native_battery_stats[14] & 0xffff) | (int32_t)(bm.ignored << 16);
    }
    void handle(int result) {
        if (result == BmCycleDone) {observeCharge(); publish();}
        pump();
        counters();
    }

    static void inboxAction(OSObject *owner, IOInterruptEventSource *, int) {
        MarbleBattery *self = OSDynamicCast(MarbleBattery, owner);
        if (!self) return;
        const uint32_t events = __atomic_exchange_n(&self->channelEvents, 0u, __ATOMIC_ACQ_REL);
        if (events) {
            const bool up = events & ChannelUp;
            if (events & ChannelLost) {
                self->wasUp = false;
                self->flag("MarblePowerValid", false);
                self->number("MarbleMonitorDeciC", 0, 64);
                self->number("MarbleMonitorUpdates", 0);
                self->monitorReadMs = 0;
                IOSimpleLockLock(gaugeLock);
                gaugeLatestValid = false;
                IOSimpleLockUnlock(gaugeLock);
                self->authTimer->cancelTimeout();
                marble_charge_auth_init(&self->auth, self->miPps ? &kChargeCrypto : nullptr);
                self->authGeneration = 0;
                self->request->cancelTimeout();self->ucsiTimer->cancelTimeout();self->ucsi={};
                self->gaugeTimer->cancelTimeout();
                if (self->hudPowerTimer) self->hudPowerTimer->cancelTimeout();
                marble_battmgr_init(&self->bm); self->bm.sdp_limit_ua = self->sdpLimit;
                self->publishThermal({});
                // Drop stale connection/charge/capacity so iOS stops showing
                // charging after the ADSP/GLINK reset.
                self->setExternalConnected(false);
                self->flag("AppleRawExternalConnected", false);
                self->setExternalChargeCapable(false);
                self->setIsCharging(false);
                self->flag("FullyCharged", false);
                self->setBatteryInstalled(false);
                self->setCurrentCapacity(0);
                self->setVoltage(0);
                self->setAmperage(0);
                self->setTimeRemaining(0xffff);
                self->number("InstantAmperage", (int64_t)0, 64);
                self->number("AverageCurrent", (int64_t)0, 64);
                self->number("AbsoluteCapacity", 0);
                self->rootDomainAcKnown = false;
                marble_battery_clear_lost(native_battery_stats);
                if (self->published) self->updateStatus();
            }
            if (up && !self->wasUp) {
                marble_battmgr_monitor(&self->bm, __atomic_load_n(&panelBlank, __ATOMIC_ACQUIRE));
                self->sendUcsi(ucsi_start(&self->ucsi,self->ucsiOutput));
                native_battery_stats[0] = self->published ? 4 : 3;
                uint8_t enable[MARBLE_BATTMGR_ENABLE_BYTES];
                marble_adsp_send(self->channel, enable, marble_battmgr_enable_request(enable));
                marble_battmgr_refresh(&self->bm, 1);
                self->pump();
                self->refresh->setTimeoutMS(kRefreshMs);
                if (self->hudFastPoll && self->hudPowerTimer) self->hudPowerTimer->setTimeoutMS(1500);
                if (__atomic_load_n(&gaugeUsers, __ATOMIC_ACQUIRE)) self->gaugeTimer->setTimeoutMS(1000);
            }
            self->wasUp = up;
        }
        if (__atomic_exchange_n(&chargerWake, 0u, __ATOMIC_ACQ_REL) && self->wasUp) {
            // A charger-plug wake must refresh even on a dark wake where the
            // panel stays blank.
            marble_battmgr_monitor(&self->bm, __atomic_load_n(&panelBlank, __ATOMIC_ACQUIRE) != 0);
            marble_battmgr_refresh(&self->bm, 0);
            self->refresh->setTimeoutMS(kRefreshMs);
            self->pump();
        }
        if (__atomic_exchange_n(&panelChanged, 0u, __ATOMIC_ACQ_REL) && self->wasUp) {
            const bool blank = __atomic_load_n(&panelBlank, __ATOMIC_ACQUIRE) != 0;
            marble_battmgr_monitor(&self->bm, blank);
            // The periodic timer pauses in retained sleep. Publish one fresh
            // snapshot on display wake, then resume the normal cadence.
            if (!blank && self->published) {
                marble_battmgr_refresh(&self->bm, 0);
                self->refresh->setTimeoutMS(kRefreshMs);
            }
            self->pump();
        }
        if (__atomic_exchange_n(&gaugeRefresh, 0u, __ATOMIC_ACQ_REL) && self->wasUp) {
            if (__atomic_load_n(&gaugeUsers, __ATOMIC_ACQUIRE)) {
                marble_battmgr_sample(&self->bm);
                self->handle(BmAnswer);
                self->gaugeTimer->setTimeoutMS(1000);
            } else {
                self->gaugeTimer->cancelTimeout();
                self->bm.sample_wanted = 0;
            }
        }
        for (;;) {
            uint8_t data[kMessage];
            uint32_t length = 0;
            IOSimpleLockLock(self->ringLock);
            if (self->ringCount) {
                auto &slot = self->ring[self->ringHead];
                length = slot.length;
                memcpy(data, slot.data, length);
                self->ringHead = (self->ringHead + 1) % kRing;
                self->ringCount--;
            }
            IOSimpleLockUnlock(self->ringLock);
            if (!length) break;
            if(length>=12&&ucsi_get32(data)==QCOM_UCSI_OWNER){
                self->sendUcsi(ucsi_receive(&self->ucsi,data,length,self->ucsiOutput));
                continue;
            }
            if (marble_charge_auth_receive(&self->auth, data, length, chargeNowMs())) {
                self->request->cancelTimeout();
                self->handle(BmAnswer);
                continue;
            }
            const bool currentRead = self->bm.in_flight && self->bm.cursor == BmCurrent;
            const bool hudSample = self->bm.sample_only == 2;
            const uint32_t before = self->bm.monitor_updates;
            const uint32_t errorsBefore = self->bm.errors;
            const int result = marble_battmgr_receive(&self->bm, data, length);
            if (self->bm.monitor_updates != before) self->monitorReadMs = chargeNowMs();
            if (hudSample && result == BmSampleDone) {
                // Fast HUD power path: refresh live mV/mA/USB telemetry without waking powerd.
                if (self->bm.valid & (1u << BmVoltage)) native_battery_stats[2] = self->bm.value[BmVoltage] / 1000;
                if (self->bm.valid & (1u << BmCurrent)) native_battery_stats[3] = -(self->bm.value[BmCurrent] / 1000);
                if (self->bm.valid & (1u << BmUsbVoltage)) native_charger_stats[5] = self->bm.value[BmUsbVoltage];
                if (self->bm.valid & (1u << BmUsbCurrent)) native_charger_stats[6] = self->bm.value[BmUsbCurrent];
            }
            if (currentRead && (result == BmAnswer || result == BmCycleDone || result == BmSampleDone) &&
                self->bm.errors == errorsBefore && (self->bm.valid & (1u << BmCurrent))) {
                MarbleBatterySnapshot sample;
                marble_battmgr_snapshot(&self->bm, &sample);
                clock_sec_t seconds;
                clock_usec_t microseconds;
                clock_get_calendar_microtime(&seconds, &microseconds);
                recordGaugeSample(sample, seconds, microseconds);
            }
            if (!self->ucsi.status_valid) self->publishCable();
            if (result == BmAnswer || result == BmCycleDone || result == BmSampleDone) self->request->cancelTimeout();
            self->handle(result);
        }
    }
    static void requestAction(OSObject *owner, IOTimerEventSource *) {
        MarbleBattery *self = OSDynamicCast(MarbleBattery, owner);
        if (!self || !self->wasUp) return;
        if (self->auth.pending) {
            marble_charge_auth_timeout(&self->auth, chargeNowMs());
            self->handle(BmAnswer);
        } else self->handle(marble_battmgr_timeout(&self->bm));
    }
    static void gaugeAction(OSObject *owner, IOTimerEventSource *sender) {
        auto *self = OSDynamicCast(MarbleBattery, owner);
        if (!self || !self->wasUp || !__atomic_load_n(&gaugeUsers, __ATOMIC_ACQUIRE)) return;
        // 22H384 PLBatteryAgent integrates each ring entry as current * volts
        // / -3600. Logging therefore requests one actual current read per
        // second, independently of the power-source property refresh.
        marble_battmgr_sample(&self->bm);
        self->handle(BmAnswer);
        sender->setTimeoutMS(1000);
    }
    static void hudPowerAction(OSObject *owner, IOTimerEventSource *sender) {
        auto *self = OSDynamicCast(MarbleBattery, owner);
        if (!self || !self->wasUp || !self->hudFastPoll) return;
        const bool parked = &native_gop_scanout_is_parked && native_gop_scanout_is_parked();
        if (!parked) {
            marble_battmgr_sample_power(&self->bm);
            self->handle(BmAnswer);
        }
        sender->setTimeoutMS(parked ? 5000 : 1500);
    }
    static void refreshAction(OSObject *owner, IOTimerEventSource *sender) {
        MarbleBattery *self = OSDynamicCast(MarbleBattery, owner);
        if (!self || !self->wasUp) return;
        // Reuse the refresh timer. Notifications must never rearm XM work.
        __atomic_store_n(&chargerWake, 0u, __ATOMIC_RELEASE);
        marble_battmgr_monitor(&self->bm, __atomic_load_n(&panelBlank, __ATOMIC_ACQUIRE));
        marble_battmgr_refresh(&self->bm, ++self->refreshes % kSlowEvery == 0);
        self->handle(BmAnswer);
        sender->setTimeoutMS(kRefreshMs);
    }

public:
    bool serializeProperties(OSSerialize *serializer) const override {
        auto *self = const_cast<MarbleBattery *>(this);
        self->setProperty("MarbleSLPI",marble_slpi_stats,sizeof(marble_slpi_stats));
        self->setProperty("MarbleSlpiChannels",marble_slpi_channels);
        int32_t adsp[16], qrtr[16], slpi[16], ssc[16], samples[35];
        for (unsigned i = 0; i < 16; ++i) {
            adsp[i] = native_adsp_stats[i];
            qrtr[i] = native_qrtr_stats[i];
            slpi[i] = native_slpi_stats[i];
            ssc[i] = native_ssc_stats[i];
        }
        for (unsigned i = 0; i < 35; ++i) samples[i] = native_ssc_samples[i];
        self->setProperty("NativeAdspStats", adsp, sizeof(adsp));
        self->setProperty("NativeAdspText", native_adsp_text);
        self->setProperty("NativeQrtrStats", qrtr, sizeof(qrtr));
        self->setProperty("NativeQrtrText", native_qrtr_text);
        self->setProperty("NativeSlpiStats", slpi, sizeof(slpi));
        self->setProperty("NativeSlpiSurvey", native_slpi_survey, sizeof(native_slpi_survey));
        self->setProperty("NativeSscStats", ssc, sizeof(ssc));
        self->setProperty("NativeSscSamples", samples, sizeof(samples));
        uint64_t idle[34];
        marble_cpu_idle_snapshot(idle);
        self->setProperty("MarbleCpuIdle", idle, sizeof(idle));
        uint32_t pickup[8];
        for (unsigned i=0;i<8;++i) pickup[i]=marble_pickup_stats[i];
        self->setProperty("MarblePickup", pickup, sizeof(pickup));
        if (marble_sensor_hid_stats) {
            unsigned hid[32] = {};
            marble_sensor_hid_stats(hid);
            self->setProperty("MarbleSensorHid", hid, sizeof(hid));
        }
        if (&marble_motion_panel) {
            uint32_t mp[12];
            for (unsigned i = 0; i < 12; ++i) mp[i] = marble_motion_panel[i];
            self->setProperty("MarbleMotionPanel", mp, sizeof(mp));
        }
        if (native_marble_touch_report) {
            char touchText[192] = {};
            native_marble_touch_report(touchText, sizeof(touchText));
            self->setProperty("MarbleTouchStatus", touchText);
        }
        if (marble_hud_report) {
            char hudText[256] = {};
            marble_hud_report(hudText, sizeof(hudText));
            self->setProperty("MarbleHudStatus", hudText);
        }
        if (marble_vrr_report) {
            char vrrText[256] = {};
            marble_vrr_report(vrrText, sizeof(vrrText));
            self->setProperty("MarbleVrrStatus", vrrText);
        }
        if (marble_cpu_report) {
            char cpuText[256] = {};
            marble_cpu_report(cpuText, sizeof(cpuText));
            self->setProperty("MarbleCpuStatus", cpuText);
        }
        self->setProperty("GasGaugeDeviceReady", gaugeNode != nullptr);
        self->setProperty("GasGaugeSampleCount", gaugeProducer, 32);
        self->setProperty("GasGaugeLoggingClients",
            __atomic_load_n(&gaugeUsers, __ATOMIC_ACQUIRE), 32);
        return IOPMPowerSource::serializeProperties(serializer);
    }
    IOReturn newUserClient(task_t task, void *security, UInt32 type,
                          OSDictionary *, IOUserClient **handler) override {
        if (type != 0) return kIOReturnUnsupported;
        auto *client = OSTypeAlloc(AppleHDQGasGaugeControlUserClient);
        if (!client || !client->initWithTask(task, security, type)) {
            OSSafeReleaseNULL(client);
            return kIOReturnNoMemory;
        }
        if (!client->attach(this)) { client->release(); return kIOReturnError; }
        if (!client->start(this)) {
            client->detach(this);
            client->release();
            return kIOReturnError;
        }
        *handler = client;
        return kIOReturnSuccess;
    }
    void free() override {
        if (gaugeLock) {
            IOSimpleLockLock(gaugeLock);
            if (gaugeInbox == inbox) gaugeInbox = nullptr;
            IOSimpleLockUnlock(gaugeLock);
        }
        if (request) request->cancelTimeout();
        if (refresh) refresh->cancelTimeout();
        if (gaugeTimer) gaugeTimer->cancelTimeout();
        if (hudPowerTimer) hudPowerTimer->cancelTimeout();
        if (authTimer) authTimer->cancelTimeout();
        if (ucsiTimer) ucsiTimer->cancelTimeout();
        if (loop) {
            if (inbox) loop->removeEventSource(inbox);
            if (request) loop->removeEventSource(request);
            if (refresh) loop->removeEventSource(refresh);
            if (gaugeTimer) loop->removeEventSource(gaugeTimer);
            if (hudPowerTimer) loop->removeEventSource(hudPowerTimer);
            if (authTimer) loop->removeEventSource(authTimer);
            if (ucsiTimer) loop->removeEventSource(ucsiTimer);
        }
        OSSafeReleaseNULL(inbox); OSSafeReleaseNULL(request); OSSafeReleaseNULL(refresh); OSSafeReleaseNULL(loop);
        OSSafeReleaseNULL(authTimer);
        OSSafeReleaseNULL(ucsiTimer);
        OSSafeReleaseNULL(hudPowerTimer);
        OSSafeReleaseNULL(gaugeTimer);
        if (ringLock) {IOSimpleLockFree(ringLock); ringLock = nullptr;}
        IOPMPowerSource::free();
    }
    bool startBattery() {
        if (!initializeGaugeMemory()) return false;
        unsigned enable = 0;
        miPps = PE_parse_boot_argn("mi-pps", &enable, sizeof(enable)) && enable == 1;
        marble_charge_auth_init(&auth, miPps ? &kChargeCrypto : nullptr);
        marble_battmgr_init(&bm);
        bm.sdp_limit_ua = configuredSdpLimit();
        sdpLimit = bm.sdp_limit_ua;
        loop = IOWorkLoop::workLoop();
        ringLock = IOSimpleLockAlloc();
        inbox = IOInterruptEventSource::interruptEventSource(this, &MarbleBattery::inboxAction);
        request = IOTimerEventSource::timerEventSource(this, &MarbleBattery::requestAction);
        refresh = IOTimerEventSource::timerEventSource(this, &MarbleBattery::refreshAction);
        gaugeTimer = IOTimerEventSource::timerEventSource(this, &MarbleBattery::gaugeAction);
        authTimer = IOTimerEventSource::timerEventSource(this, &MarbleBattery::authAction);
        ucsiTimer = IOTimerEventSource::timerEventSource(this, &MarbleBattery::ucsiAction);
        if (!loop || !ringLock || !inbox || !request || !refresh || !gaugeTimer || !ucsiTimer || !authTimer || loop->addEventSource(inbox) != kIOReturnSuccess ||
            loop->addEventSource(request) != kIOReturnSuccess || loop->addEventSource(refresh) != kIOReturnSuccess ||
            loop->addEventSource(gaugeTimer) != kIOReturnSuccess ||
            loop->addEventSource(authTimer) != kIOReturnSuccess ||
            loop->addEventSource(ucsiTimer) != kIOReturnSuccess)
            return false;
        unsigned hudArg = 1;
        PE_parse_boot_argn("marble-hud", &hudArg, sizeof(hudArg));
        hudFastPoll = hudArg == 1;
        if (hudFastPoll) {
            hudPowerTimer = IOTimerEventSource::timerEventSource(this, &MarbleBattery::hudPowerAction);
            if (!hudPowerTimer || loop->addEventSource(hudPowerTimer) != kIOReturnSuccess) {
                OSSafeReleaseNULL(hudPowerTimer);
                hudFastPoll = false;
            }
        }
        native_battery_stats[0] = 1;
        const MarbleAdspClient client = {&MarbleBattery::dspState, &MarbleBattery::dspReceive};
        channel = marble_adsp_channel ? marble_adsp_channel("PMIC_RTR_ADSP_APPS", 1024, 4, 0, &client, this) : nullptr;
        if (!channel) return false;
        native_battery_stats[0] = 2;
        IOSimpleLockLock(gaugeLock);
        gaugeInbox = inbox;
        IOSimpleLockUnlock(gaugeLock);
        return true;
    }
};
OSDefineMetaClassAndStructors(MarbleBattery, IOPMPowerSource)

class AppleHDQGasGaugeControl : public MarbleBattery {
    OSDeclareDefaultStructors(AppleHDQGasGaugeControl)
};
OSDefineMetaClassAndStructors(AppleHDQGasGaugeControl, MarbleBattery)

// Called by BatteryProbe.cpp once this file's classes are registered.
extern "C" void marble_battery_start(void) {
    MarbleBattery *battery = OSTypeAlloc(AppleHDQGasGaugeControl);
    if (!battery || !battery->init() || !battery->attach(IOService::getPlatform())) {
        if (battery) battery->release();
        native_battery_stats[0] = -1;
        return;
    }
    if (!battery->startBattery()) {
        native_battery_stats[0] = native_battery_stats[0] > 0 ? -native_battery_stats[0] - 1 : -1;
        battery->detach(IOService::getPlatform());
        battery->release();
        return;
    }
    battery->release();  // the platform's attachment keeps it
}
