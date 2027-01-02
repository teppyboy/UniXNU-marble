#!/usr/bin/env python3
"""Host-test QcomIrisDeviceRelease cleanup when the IOMMU unmap fails."""
import subprocess
import tempfile
from pathlib import Path

root = Path(__file__).resolve().parents[2]
source = (root / 'package/MarbleVideo.cpp').read_text()


def extract_function(text, signature):
    start = text.index(signature)
    end = text.index('\n}', start) + 2
    return text[start:end]


release = extract_function(source, 'void QcomIrisDeviceRelease(QcomIrisBuffer *b)')

harness = r'''
#include <cassert>
#include <cstdint>

constexpr int kIODirectionInOut = 0;
struct IOMemoryDescriptor {
    unsigned completes, releases;
    int complete(int) { ++completes; return 0; }
    void release() { ++releases; }
};
struct QcomIrisBuffer {
    IOMemoryDescriptor *memory;
    uint32_t iova;
    uint64_t offset;
    uint64_t bytes;
    void *va;
    void *handle;
};
struct Mmu { int dummy; };
struct VideoState { Mmu mmu; } v;
volatile int32_t native_video_stats[24];
static int unmapResult = -1;
static int qcom_iris_mmu_unmap(Mmu *, uint32_t, uint64_t) { return unmapResult; }
static void IOLog(const char *, ...) {}
''' + release + r'''

int main() {
    for (auto &stat : native_video_stats) stat = 0;
    IOMemoryDescriptor memory{};
    QcomIrisBuffer buffer = {&memory, 0x1234, 0, 4096, nullptr, nullptr};
    native_video_stats[17] = 1;
    unmapResult = -1;
    QcomIrisDeviceRelease(&buffer);
    assert(memory.completes == 1 && memory.releases == 1);
    assert(native_video_stats[17] == 0);
    assert(buffer.memory == nullptr && buffer.iova == 0 && buffer.bytes == 0);

    IOMemoryDescriptor okMemory{};
    QcomIrisBuffer okBuffer = {&okMemory, 0x2000, 0, 8192, nullptr, nullptr};
    native_video_stats[17] = 1;
    unmapResult = 0;
    QcomIrisDeviceRelease(&okBuffer);
    assert(okMemory.completes == 1 && okMemory.releases == 1);
    assert(native_video_stats[17] == 0 && okBuffer.memory == nullptr);

    // A null buffer is a no-op.
    QcomIrisBuffer empty{};
    QcomIrisDeviceRelease(&empty);
}
'''

with tempfile.TemporaryDirectory() as tmp:
    exe = Path(tmp) / 'video_release'
    subprocess.run(['c++', '-std=c++17', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-fno-sanitize-recover=all',
                    '-x', 'c++', '-', '-o', exe],
                   input=harness, text=True, check=True)
    subprocess.run([exe], check=True, timeout=60)
print('PASS: QcomIrisDeviceRelease completes and releases memory and restores live-buffer stats on unmap failure')
