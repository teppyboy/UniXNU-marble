#!/usr/bin/env python3
"""Host-test the DSP send queues across a channel close, using the driver's own functions."""
import subprocess
import tempfile
from pathlib import Path

source = (Path(__file__).resolve().parents[2] / 'package/MarbleAdsp.cpp').read_text()


def function(signature):
    start = source.index(signature)
    return source[start:source.index('\n}', start) + 2] + '\n'


harness = r'''
#include <cassert>
#include <cstdint>
#include <cstring>
#include <vector>
#define MARBLE_ADSP_MAX_MESSAGE 512u
constexpr unsigned kClients = 4, kQueue = 8, kEvSend = 1;
constexpr int QcomGlinkOk = 0, QcomGlinkAgain = 1;
struct Message { uint32_t length; uint8_t data[MARBLE_ADSP_MAX_MESSAGE]; };
struct QcomGlink {};
struct QcomGlinkChannel { int up; };
struct MarbleAdspClient { void (*state)(void *, int); void (*receive)(void *, const uint8_t *, uint32_t); };
struct MarbleAdspChannel {
    MarbleAdspClient client; void *context; QcomGlinkChannel *glink; Message *queue; uint32_t head, count;
};
struct IOLock { bool held; } lock;
IOLock *gClientLock = &lock;
void IOLockLock(IOLock *l) { assert(!l->held); l->held = true; }
void IOLockUnlock(IOLock *l) { assert(l->held); l->held = false; }
void wake(unsigned) {}
struct Runtime { bool running = true; } runtime, *gSlpiRuntime = &runtime;
MarbleAdspChannel gClients[kClients], slpi[kClients], *gSlpiClients = slpi;
uint32_t gClientCount = 1, gSlpiClientCount = 1;
QcomGlink gGlink, gSlpiGlink;
bool blocked;
std::vector<uint8_t> sent;
int qcom_glink_send(QcomGlink *, QcomGlinkChannel *, const void *data, uint32_t) {
    if (blocked) return QcomGlinkAgain;
    sent.push_back(*static_cast<const uint8_t *>(data));
    return QcomGlinkOk;
}
''' + ''.join(map(function, (
    'void clientState(void *context', 'void pumpSends() {',
    'extern "C" int marble_adsp_send(', 'extern "C" int marble_slpi_send('))) + r'''
using Send = int (*)(MarbleAdspChannel *, const void *, uint32_t);
struct Client { MarbleAdspChannel *channel; Send send; };
// A client may queue its opening message from the state callback, which must not hold the lock.
void state(void *context, int up) {
    assert(!lock.held);
    auto *c = static_cast<Client *>(context);
    const uint8_t hello = 0xee;
    if (up) assert(!c->send(c->channel, &hello, 1));
}
void check(MarbleAdspChannel *c, Send send) {
    Message queue[kQueue];
    QcomGlinkChannel glink = {0};
    Client client = {c, send};
    *c = {{state, nullptr}, &client, &glink, queue, 0, 0};
    auto post = [&](uint8_t id) { return send(c, &id, 1); };
    auto pump = [&] { sent.clear(); pumpSends(); return sent; };
    using Ids = std::vector<uint8_t>;

    assert(!post(1));                       // queued before the first open: kept
    assert(pump().empty());
    glink.up = 1; clientState(c, &glink, 1);
    assert(pump() == (Ids{1, 0xee}));

    blocked = true;                         // the DSP stops reading, the queue fills
    for (uint8_t id = 10; id < 10 + kQueue; ++id) assert(!post(id));
    assert(post(99) == -1);
    assert(pump().empty() && c->count == kQueue);
    glink.up = 0; clientState(c, &glink, 0);
    blocked = false;
    glink.up = 1; clientState(c, &glink, 1);
    assert(pump() == Ids{0xee});            // nothing from the closed session
    assert(!post(20) && pump() == Ids{20});
    gClients[0].glink = slpi[0].glink = nullptr;
}
int main() {
    check(&gClients[0], marble_adsp_send);
    check(&slpi[0], marble_slpi_send);
}
'''
with tempfile.TemporaryDirectory() as tmp:
    exe = Path(tmp) / 'queue'
    subprocess.run(['c++', '-std=c++17', '-Wall', '-Wextra', '-Werror', '-fsanitize=address,undefined',
                    '-fno-sanitize-recover=all', '-x', 'c++', '-', '-o', exe],
                   input=harness, text=True, check=True)
    subprocess.run([exe], check=True, timeout=60)
print('PASS: ADSP and SLPI queues keep early sends and drop unsent messages when a channel closes')
