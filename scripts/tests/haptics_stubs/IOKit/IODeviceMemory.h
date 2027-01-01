#ifndef MARBLE_TEST_IODEVICEMEMORY_H
#define MARBLE_TEST_IODEVICEMEMORY_H
#include <stdint.h>
#define kIOMapAnywhere 1u
#define kIOMapInhibitCache 2u
class IOMemoryMap {
public:
    void *getVirtualAddress() { return nullptr; }
};
class IODeviceMemory {
public:
    static IODeviceMemory *withRange(uint64_t, uint64_t) { return nullptr; }
    IOMemoryMap *map(int) { return nullptr; }
    void release() {}
};
#ifndef OSSafeReleaseNULL
#define OSSafeReleaseNULL(x) do { if (x) { (x)->release(); x = nullptr; } } while (0)
#endif
#endif
