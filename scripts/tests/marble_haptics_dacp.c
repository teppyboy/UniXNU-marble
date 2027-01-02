// SPDX-License-Identifier: BSD-2-Clause-Patent
// Assert the physical Actuator device keeps UID "Actuator" and exposes the
// Device_Actuator_Aspen contract so VirtualAudio creates the 'pact' port.
#include <CoreAudio/AudioServerPlugIn.h>
#include <CoreFoundation/CoreFoundation.h>
#include <stdatomic.h>
#include <string.h>
#include <stdio.h>
#include <assert.h>
#include "../../hal/MarbleHapticsPlugIn.c"

static unsigned changedCount;
static AudioObjectID changedObject;
static UInt32 changedSelectors[4];
static UInt32 changedScopes[4];
static OSStatus hostPropertiesChanged(AudioServerPlugInHostRef h, AudioObjectID object,
    UInt32 count, const AudioObjectPropertyAddress *addresses) {
    (void)h;
    assert(object == kActuator && count == 1);
    changedObject = object;
    for (UInt32 i = 0; i < count; ++i) {
        changedSelectors[changedCount] = addresses[i].mSelector;
        changedScopes[changedCount] = addresses[i].mScope;
        ++changedCount;
    }
    return 0;
}

static UInt32 wordProperty(AudioServerPlugInDriverRef api, AudioObjectID object,
    UInt32 selector, UInt32 scope) {
    AudioObjectPropertyAddress address = {selector, scope, 0};
    UInt32 value = 0, size = sizeof(value);
    assert((*api)->GetPropertyData(api, object, 0, &address, 0, NULL, sizeof(value), &size, &value) == 0);
    assert(size == sizeof(value));
    return value;
}

int main(void) {
    AudioServerPlugInDriverRef api = MarbleHaptics_Create(NULL, kAudioServerPlugInTypeUUID);
    assert(api);
    AudioServerPlugInHostInterface testHost = {.PropertiesChanged = hostPropertiesChanged};
    assert((*api)->Initialize(api, &testHost) == 0);

    // The plugin device must stay the physical "Actuator"; claiming
    // "VirtualAudioDevice_Actuator" collides with VirtualAudio's own VAD.
    AudioObjectPropertyAddress address = {kAudioDevicePropertyDeviceUID, kAudioObjectPropertyScopeGlobal, 0};
    CFStringRef uid = NULL;
    UInt32 size = sizeof(uid);
    assert((*api)->GetPropertyData(api, kActuator, 0, &address, 0, NULL, sizeof(uid), &size, &uid) == 0);
    assert(uid && CFEqual(uid, CFSTR("Actuator")));
    CFRelease(uid);
    assert(wordProperty(api, kActuator, kAudioDevicePropertyTransportType, kAudioObjectPropertyScopeGlobal) ==
        kAudioDeviceTransportTypeBuiltIn);
    uid = NULL; size = sizeof(uid);
    address = (AudioObjectPropertyAddress){kAudioObjectPropertyName, kAudioObjectPropertyScopeGlobal, 0};
    assert((*api)->GetPropertyData(api, kPlugin, 0, &address, 0, NULL, sizeof(uid), &size, &uid) == 0);
    assert(uid && CFEqual(uid, CFSTR("MarbleHaptics")));
    CFRelease(uid);

    // Two-channel signed 16-bit PCM output, matching Device_Actuator_Aspen.
    address = (AudioObjectPropertyAddress){kAudioStreamPropertyVirtualFormat, kAudioObjectPropertyScopeGlobal, 0};
    AudioStreamBasicDescription format;
    size = sizeof(format);
    assert((*api)->GetPropertyData(api, kStream, 0, &address, 0, NULL, sizeof(format), &size, &format) == 0);
    assert(format.mSampleRate == 48000 && format.mFormatID == kAudioFormatLinearPCM);
    assert(format.mChannelsPerFrame == 2 && format.mBitsPerChannel == 16);
    assert(format.mBytesPerFrame == 4 && format.mBytesPerPacket == 4 && format.mFramesPerPacket == 1);
    assert((format.mFormatFlags & kAudioFormatFlagIsSignedInteger) && !(format.mFormatFlags & kAudioFormatFlagIsFloat));

    // Device_Actuator_Aspen's data source, mute, volume and clock properties.
    assert(wordProperty(api, kActuator, kDevicePropertyDataSource, kAudioObjectPropertyScopeGlobal) == 'pact');
    assert(wordProperty(api, kActuator, kDevicePropertyDataSources, kAudioObjectPropertyScopeGlobal) == 'pact');
    assert(wordProperty(api, kActuator, kDevicePropertyMute, kAudioObjectPropertyScopeOutput) == 0);
    assert(wordProperty(api, kActuator, kAudioDevicePropertyClockAlgorithm, kAudioObjectPropertyScopeGlobal) ==
        kAudioDeviceClockAlgorithmRaw);
    assert(wordProperty(api, kActuator, kAudioDevicePropertyClockIsStable, kAudioObjectPropertyScopeGlobal) == 1);
    assert(wordProperty(api, kActuator, 'siso', kAudioObjectPropertyScopeGlobal) == 0);
    assert(wordProperty(api, kActuator, 'exsm', kAudioObjectPropertyScopeGlobal) == 0);
    assert(wordProperty(api, kActuator, 'drte', kAudioObjectPropertyScopeGlobal) == 0);
    assert(wordProperty(api, kActuator, 'auto', kAudioObjectPropertyScopeGlobal) == 0);

    // 'accs' is an empty CFArray, not a UInt32 zero.
    address = (AudioObjectPropertyAddress){'accs', kAudioObjectPropertyScopeGlobal, 0};
    CFArrayRef ports = NULL; size = sizeof(ports);
    assert((*api)->GetPropertyData(api, kActuator, 0, &address, 0, NULL, sizeof(ports), &size, &ports) == 0);
    assert(ports && CFGetTypeID(ports) == CFArrayGetTypeID() && CFArrayGetCount(ports) == 0);
    CFRelease(ports);

    // Mute and decibel volume are settable and notify the host.
    AudioObjectPropertyAddress muteAddress = {kDevicePropertyMute, kAudioObjectPropertyScopeOutput, 0};
    Boolean settable = false;
    assert((*api)->IsPropertySettable(api, kActuator, 0, &muteAddress, &settable) == 0 && settable);
    UInt32 muted = 1;
    assert((*api)->SetPropertyData(api, kActuator, 0, &muteAddress, 0, NULL, sizeof(muted), &muted) == 0);
    assert(wordProperty(api, kActuator, kDevicePropertyMute, kAudioObjectPropertyScopeOutput) == 1);
    AudioObjectPropertyAddress volumeAddress = {kDevicePropertyVolumeDecibels, kAudioObjectPropertyScopeOutput, 0};
    assert((*api)->IsPropertySettable(api, kActuator, 0, &volumeAddress, &settable) == 0 && settable);
    Float32 volume = -6.0f;
    assert((*api)->SetPropertyData(api, kActuator, 0, &volumeAddress, 0, NULL, sizeof(volume), &volume) == 0);
    Float32 readback = 0; size = sizeof(readback);
    assert((*api)->GetPropertyData(api, kActuator, 0, &volumeAddress, 0, NULL, sizeof(readback), &size, &readback) == 0);
    assert(readback == -6.0f);
    assert(changedCount == 2 && changedObject == kActuator);
    assert(changedSelectors[0] == kDevicePropertyMute && changedScopes[0] == kAudioObjectPropertyScopeOutput);
    assert(changedSelectors[1] == kDevicePropertyVolumeDecibels && changedScopes[1] == kAudioObjectPropertyScopeOutput);

    // The VAD's 'dacp' and 'ptyp' belong to VirtualAudio, not the physical device.
    AudioObjectPropertyAddress custom = {'dacp', kAudioObjectPropertyScopeGlobal, 0};
    assert(!(*api)->HasProperty(api, kActuator, 0, &custom));
    custom.mSelector = 'ptyp';
    assert(!(*api)->HasProperty(api, kActuator, 0, &custom));
    custom.mSelector = kAudioObjectPropertyCustomPropertyInfoList;
    assert((*api)->HasProperty(api, kActuator, 0, &custom));
    UInt32 customSize = 0;
    assert((*api)->GetPropertyDataSize(api, kActuator, 0, &custom, 0, NULL, &customSize) == 0 && !customSize);

    puts("PASS: Actuator keeps UID 'Actuator', two-channel PCM and Device_Actuator_Aspen properties; VAD dacp/ptyp stay VirtualAudio's");
    return 0;
}
