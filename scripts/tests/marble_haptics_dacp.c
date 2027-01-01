// SPDX-License-Identifier: BSD-2-Clause-Patent
// Assert 'dacp' exposes the actuator 'pact' port without a self-notification storm.
#include <CoreAudio/AudioServerPlugIn.h>
#include <CoreFoundation/CoreFoundation.h>
#include <dlfcn.h>
#include <string.h>
#include <stdio.h>
#include <assert.h>
static OSStatus fakeGetPropertyData(AudioObjectID object, const AudioObjectPropertyAddress *a,
    UInt32 qs, const void *q, UInt32 *size, void *data);
static void *fakeDlsym(void *handle, const char *name) {
    (void)handle;
    if (!strcmp(name, "AudioObjectGetPropertyData")) return (void *)fakeGetPropertyData;
    return NULL;
}
#define dlsym fakeDlsym
#include "../../hal/MarbleHapticsPlugIn.c"
#undef dlsym

static unsigned dacpNotifications;
static OSStatus hostPropertiesChanged(AudioServerPlugInHostRef h, AudioObjectID object,
    UInt32 count, const AudioObjectPropertyAddress *addresses) {
    (void)h;
    if (object == kActuator && count == 1 && addresses[0].mSelector == 'dacp') {
        ++dacpNotifications;
        // Model a host that re-enters resolution during the notification.
        resolveHostActuatorTick(NULL);
    }
    return 0;
}
static OSStatus fakeGetPropertyData(AudioObjectID object, const AudioObjectPropertyAddress *a,
    UInt32 qs, const void *q, UInt32 *size, void *data) {
    (void)qs; (void)q;
    if (object == 1 && a->mSelector == 'uidd') {
        *(AudioObjectID *)data = kActuator; // 24C101 resolves back to our own actuator.
        *size = sizeof(AudioObjectID);
        return 0;
    }
    return kAudioHardwareUnknownPropertyError;
}
static CFArrayRef readDacp(AudioServerPlugInDriverRef api) {
    AudioObjectPropertyAddress address = {'dacp', kAudioObjectPropertyScopeGlobal, 0};
    UInt32 size = sizeof(CFArrayRef);
    CFArrayRef array = NULL;
    assert((*api)->GetPropertyData(api, kActuator, 0, &address, 0, NULL, sizeof(array), &size, &array) == 0);
    assert(array && CFGetTypeID(array) == CFArrayGetTypeID());
    return array;
}
int main(void) {
    AudioServerPlugInDriverRef api = MarbleHaptics_Create(NULL, kAudioServerPlugInTypeUUID);
    assert(api);
    AudioServerPlugInHostInterface testHost = {.PropertiesChanged = hostPropertiesChanged};
    host = &testHost;
    // Before UID resolution, 'dacp' still exposes our actuator port.
    CFArrayRef array = readDacp(api);
    assert(CFArrayGetCount(array) == 1);
    SInt32 port = 0;
    CFNumberRef number = CFArrayGetValueAtIndex(array, 0);
    assert(number && CFGetTypeID(number) == CFNumberGetTypeID());
    assert(CFNumberGetValue(number, kCFNumberSInt32Type, &port) && port == kActuator);
    CFRelease(array);
    // Resolve: self resolution is stored, not skipped.
    resolveHostActuatorTick(NULL);
    assert(atomic_load(&hostActuatorID) == kActuator);
    assert(dacpNotifications == 1);
    // Repeated resolves (including re-entrant ones) never notify again.
    for (unsigned i = 0; i < 8; ++i) resolveHostActuatorTick(NULL);
    assert(dacpNotifications == 1);
    // The exposed port declares 'pact'.
    AudioObjectPropertyAddress ptypAddress = {'ptyp', kAudioObjectPropertyScopeGlobal, 0};
    UInt32 ptyp = 0, size = sizeof(ptyp);
    assert((*api)->GetPropertyData(api, (AudioObjectID)port, 0, &ptypAddress, 0, NULL,
        sizeof(ptyp), &size, &ptyp) == 0);
    assert(ptyp == 'pact');
    // 'dacp' still returns exactly the actuator after resolution.
    array = readDacp(api);
    assert(CFArrayGetCount(array) == 1);
    number = CFArrayGetValueAtIndex(array, 0);
    port = 0;
    assert(CFNumberGetValue(number, kCFNumberSInt32Type, &port) && port == kActuator);
    CFRelease(array);
    puts("PASS: dacp is non-empty, resolves to the pact actuator port, and notifies once without a self-loop");
    return 0;
}
