#ifndef MARBLE_TEST_IOLIB_H
#define MARBLE_TEST_IOLIB_H
#include <stddef.h>
#include <stdint.h>
#define kIOReturnBadArgument 0xe00002c2u
#define kIOReturnNotPermitted 0xe00002c1u
#define kIOReturnNoMemory 0xe00002bdU
#define kIOReturnNotAttached 0xe00002c6u
#define kIOReturnTimeout 0xe00002d6u
#define kIOReturnNotReady 0xe00002d8u
#define kIOReturnIOError 0xe00002c5u
#ifdef __cplusplus
extern "C" {
#endif
void *IOMalloc(size_t size);
void IOFree(void *address, size_t size);
void IOLog(const char *format, ...);
void IODelay(unsigned microseconds);
#ifdef __cplusplus
}
#endif
#endif
