#!/usr/bin/env python3
"""Host-test microphone/speaker publish retry and one-shot caching."""
import subprocess
import tempfile
from pathlib import Path

root = Path(__file__).resolve().parents[2]
device_source = (root / 'package/MarbleCodecDevice.cpp').read_text()
input_source = (root / 'package/audio/MarbleAudioInput.inc').read_text()
audio_source = (root / 'package/MarbleAudio.cpp').read_text()


def extract(source, signature, end='\n}'):
    start = source.index(signature)
    return source[start:source.index(end, start) + len(end)]


device_functions = '\n'.join([
    extract(device_source, 'static unsigned ioa2State;', end='\n'),
    extract(device_source, 'static bool hapticReadyPublished;', end='\n'),
    extract(device_source, 'static bool ensureAudioDeviceReady(IOService **outProvider)'),
    extract(device_source, 'extern "C" bool marble_mic_publish()'),
    extract(device_source, 'extern "C" bool marble_speaker_publish()'),
])

device_harness = r'''
#include <cassert>
#include <cstdint>
#include <cstring>

struct IOService {
    static IOService *getPlatform();
};
struct OSSymbol {
    void release() const {}
    static const OSSymbol *withCString(const char *);
};
struct OSMetaClass {
    unsigned getClassSize() const;
    static const OSMetaClass *getMetaClassWithName(const OSSymbol *);
    static void *preModLoad(const char *);
    static int postModLoad(void *);
};
struct IOAudio2Device { int dummy; };
struct kmod_info_t { const char *name; };
static kmod_info_t g_kernel_kmod_info = {"marble"};

static IOService platformService;
static OSSymbol symbol;
static OSMetaClass meta;
static bool failTimebase, failInit, failAttach, failStart;
static int kextResult = 0;
static void *preLoadResult = reinterpret_cast<void *>(1);
static int postLoadResult = 0;

IOService *IOService::getPlatform() { return &platformService; }
const OSMetaClass *OSMetaClass::getMetaClassWithName(const OSSymbol *) { return &meta; }
unsigned OSMetaClass::getClassSize() const { return sizeof(IOAudio2Device); }
void *OSMetaClass::preModLoad(const char *) { return preLoadResult; }
int OSMetaClass::postModLoad(void *) { return postLoadResult; }
const OSSymbol *OSSymbol::withCString(const char *) { return &symbol; }

static constexpr int kOSReturnSuccess = 0;
static int OSKextLoadKextWithIdentifier(const char *) { return kextResult; }
static bool initTimebase() { return !failTimebase; }
static void marble_ioa2_init() {}
static bool publishHapticReady(IOService *) { return false; }
static void OSSafeReleaseNULL(const OSSymbol *&p) { p = nullptr; }

struct MarbleCodecDevice {
    static unsigned created, initCalls, attachCalls, startCalls, detachCalls, releaseCalls;
    MarbleCodecDevice() { ++created; }
    bool init() { ++initCalls; return !failInit; }
    bool attach(IOService *) { ++attachCalls; return !failAttach; }
    bool start(IOService *) { ++startCalls; return !failStart; }
    void detach(IOService *) { ++detachCalls; }
    void release() { ++releaseCalls; }
    void asSpeaker() {}
};
unsigned MarbleCodecDevice::created, MarbleCodecDevice::initCalls, MarbleCodecDevice::attachCalls;
unsigned MarbleCodecDevice::startCalls, MarbleCodecDevice::detachCalls, MarbleCodecDevice::releaseCalls;
template <typename T> static void OSSafeReleaseNULL(T *&p) {
    if (p) { p->release(); p = nullptr; }
}
#define OSTypeAlloc(T) (new T())

volatile uint32_t native_xigua_ioa2[20], marble_speaker_ioa2[20];
static auto *const diag = native_xigua_ioa2;
static const OSMetaClass *parentClass;
''' + device_functions + r'''

int main() {
    for (unsigned i = 0; i < 20; ++i) { native_xigua_ioa2[i] = 0; marble_speaker_ioa2[i] = 0; }

    // First failure during timebase init resets the ensure state.
    failTimebase = true;
    assert(!marble_mic_publish());
    assert(native_xigua_ioa2[0] == 0);
    assert(MarbleCodecDevice::created == 0);

    // Kext load failure also allows a later retry.
    failTimebase = false;
    kextResult = -1;
    assert(!marble_mic_publish());
    assert(native_xigua_ioa2[0] == 0);
    assert(MarbleCodecDevice::created == 0);

    // Device start failure clears publish state; retry succeeds.
    kextResult = 0;
    failStart = true;
    assert(!marble_mic_publish());
    assert(native_xigua_ioa2[0] == 0);
    assert(MarbleCodecDevice::created == 1 && MarbleCodecDevice::startCalls == 1);
    failStart = false;
    assert(marble_mic_publish());
    assert(native_xigua_ioa2[0] == 6);
    assert(MarbleCodecDevice::created == 2 && MarbleCodecDevice::startCalls == 2);
    // Cached success returns immediately without allocating another device.
    assert(marble_mic_publish());
    assert(MarbleCodecDevice::created == 2);

    // Speaker publish follows the same clear-on-failure rule.
    failAttach = true;
    assert(!marble_speaker_publish());
    assert(marble_speaker_ioa2[0] == 0);
    failAttach = false;
    assert(marble_speaker_publish());
    assert(marble_speaker_ioa2[0] == 6);
    const unsigned created = MarbleCodecDevice::created;
    assert(marble_speaker_publish());
    assert(MarbleCodecDevice::created == created);
}
'''

input_functions = '\n'.join([
    extract(input_source, 'static bool canPublishSpeaker()'),
    extract(input_source, 'static bool canPublishMic()'),
    extract(input_source, 'static bool publishPending()'),
    extract(input_source, 'static void publish()'),
])

input_harness = r'''
#include <cassert>
#include <cstdint>
#include <cstring>
#include "audio/MarbleAudioGate.h"

volatile uint32_t native_xigua_input[40], native_xigua_input_mics[48], marble_speaker_ioa2[20];
static auto *const diag = native_xigua_input;
static bool up = true, stopping = false, graphsReady = true;
static uint64_t vgDemand = 0;
static unsigned bootStage = 98;
static bool PE_parse_boot_argn(const char *name, void *value, unsigned size) {
    if (strcmp(name, "marble-ipa-stage") != 0 || size < sizeof(unsigned)) return false;
    *static_cast<unsigned *>(value) = bootStage;
    return true;
}
static bool micNext = true;
static unsigned micCalls, speakerCalls;
bool marble_mic_publish() { ++micCalls; return micNext; }
bool marble_speaker_publish() {
    ++speakerCalls;
    marble_speaker_ioa2[0] = 6;
    return true;
}
namespace input {
static bool occupied = false;
''' + input_functions + r'''
}
int main() {
    for (unsigned i = 0; i < 40; ++i) native_xigua_input[i] = 0;
    for (unsigned i = 0; i < 48; ++i) native_xigua_input_mics[i] = 0;
    for (unsigned i = 0; i < 20; ++i) marble_speaker_ioa2[i] = 0;

    // First publish: mic fails while speaker succeeds. The gate remains pending.
    micNext = false;
    input::publish();
    assert(native_xigua_input[0] == 0 && native_xigua_input_mics[0] == 0);
    assert(marble_speaker_ioa2[0] == 6);
    assert(input::publishPending());
    const unsigned firstMicCalls = micCalls;

    // Retry succeeds and clears the pending state, stopping further retries.
    micNext = true;
    input::publish();
    assert(micCalls == firstMicCalls + 1);
    assert(native_xigua_input[0] == 1 && native_xigua_input_mics[0] == 1);
    assert(!input::publishPending());

    // Occupancy blocks mic publish without spinning; clearing it makes it pending again.
    native_xigua_input[0] = 0;
    input::occupied = true;
    assert(!input::publishPending());
    input::occupied = false;
    assert(input::publishPending());

    // Stopping suppresses both speaker and microphone retries.
    stopping = true;
    assert(!input::publishPending());
    stopping = false;
    graphsReady = false;
    assert(!input::publishPending());
    graphsReady = true;
    assert(input::publishPending());
    micNext = true;
    input::publish();
    assert(!input::publishPending());
}
'''

# Static checks that the worker uses the retry state and wakes on occupancy clear.
assert 'if (input::publishPending())' in audio_source
assert 'const bool publishPending = graphsReady && up && !stopping && input::publishPending();' in audio_source
occupied_start = audio_source.index('extern "C" void marble_voice_occupied(bool occupied)')
occupied_end = audio_source.index('\n}', occupied_start)
occupied_body = audio_source[occupied_start:occupied_end]
assert 'IOLockWakeup(lock,&count,false);' in occupied_body

with tempfile.TemporaryDirectory() as tmp:
    root_tmp = Path(tmp)
    exe = root_tmp / 'publish_device'
    subprocess.run(['c++', '-std=c++17', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-fno-sanitize-recover=all',
                    '-x', 'c++', '-', '-o', exe],
                   input=device_harness, text=True, check=True)
    subprocess.run([exe], check=True, timeout=60)

    exe = root_tmp / 'publish_gate'
    subprocess.run(['c++', '-std=c++17', '-Wall', '-Wextra', '-Werror',
                    '-I', str(root / 'package'),
                    '-fsanitize=address,undefined', '-fno-sanitize-recover=all',
                    '-x', 'c++', '-', '-o', exe],
                   input=input_harness, text=True, check=True)
    subprocess.run([exe], check=True, timeout=60)

print('PASS: audio publish clears transient failures, retries until success and wakes on occupancy clear')
