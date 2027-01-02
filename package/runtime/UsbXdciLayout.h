#pragma once
#include <stdint.h>
// AppleUSBXDCI, 24B119.
// profiles/abi/kernel/appleusbxdci.json pins the instance size (9808 == 0x2650)
// and vtable slots, but does not record ivar offsets. The offsets below are the
// 24B119 AppleUSBXDCI ivar layout used by the board glue (start() stores the
// provider map at 0x448 and register base at 0x450; AppleUSBXDCI reads/writes
// the periodic word at 0x58c and the four-word parameter block at 0x2628).
// Keep them in one documented layout view so any drift fails compile time.
static_assert(sizeof(AppleUSBXDCI) == 0x2650, "24B119 AppleUSBXDCI layout");
struct MarbleAppleUSBXDCILayoutView {
    uint8_t reserved0[0x448];
    uintptr_t map;                 // 0x448 IOMemoryMap * of the provider register window
    uintptr_t registers;           // 0x450 volatile uint32_t * register base
    uint8_t reserved1[0x58c - 0x458];
    uint32_t periodic;             // 0x58c XDCI_PERIODIC_USAGE word
    uint8_t reserved2[0x2628 - 0x590];
    uint32_t parameters[4];        // 0x2628 XDCI_PARAMETERS: events, PWRDNSCALE, nump, setup unit
    uint8_t reserved3[0x2650 - 0x2638];
};
static_assert(sizeof(MarbleAppleUSBXDCILayoutView) == 0x2650, "24B119 AppleUSBXDCI layout view");
static_assert(__builtin_offsetof(MarbleAppleUSBXDCILayoutView, map) == 0x448, "AppleUSBXDCI map ivar");
static_assert(__builtin_offsetof(MarbleAppleUSBXDCILayoutView, registers) == 0x450, "AppleUSBXDCI registers ivar");
static_assert(__builtin_offsetof(MarbleAppleUSBXDCILayoutView, periodic) == 0x58c, "AppleUSBXDCI periodic ivar");
static_assert(__builtin_offsetof(MarbleAppleUSBXDCILayoutView, parameters) == 0x2628, "AppleUSBXDCI parameters ivar");
constexpr unsigned kXdciMap = 0x448, kXdciRegisters = 0x450;
constexpr unsigned kXdciPeriodic = 0x58c, kXdciParameters = 0x2628;
static_assert(kXdciMap == __builtin_offsetof(MarbleAppleUSBXDCILayoutView, map), "kXdciMap drift");
static_assert(kXdciRegisters == __builtin_offsetof(MarbleAppleUSBXDCILayoutView, registers), "kXdciRegisters drift");
static_assert(kXdciPeriodic == __builtin_offsetof(MarbleAppleUSBXDCILayoutView, periodic), "kXdciPeriodic drift");
static_assert(kXdciParameters == __builtin_offsetof(MarbleAppleUSBXDCILayoutView, parameters), "kXdciParameters drift");
