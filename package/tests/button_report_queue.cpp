// SPDX-License-Identifier: BSD-2-Clause-Patent
#include "../MarbleButtonReports.h"
#include <assert.h>
#include <vector>
#include <utility>
int main() {
    MarbleButtonReports queue;
    MarbleButtonReport nodes[9] = {};
    const uint32_t masks[] = {0,2,0,4,12,8,0,2,0};
    const uint64_t ticks[] = {1,100,108,120,130,140,150,200,2200};
    for (unsigned i=0;i<9;++i) {
        nodes[i].mask=masks[i];nodes[i].timestamp=ticks[i];
        assert(queue.append(&nodes[i]));
        // Each failed HID attempt keeps the original report, including its time.
        assert(queue.head==&nodes[0] && queue.head->timestamp==1);
    }
    assert(queue.count==9);
    std::vector<std::pair<uint32_t,uint64_t>> delivered;
    while(queue.head) {
        delivered.emplace_back(queue.head->mask,queue.head->timestamp);
        queue.completed();
    }
    assert(!queue.tail && queue.count==0 && queue.delivered==0);
    for(unsigned i=0;i<9;++i)assert(delivered[i]==std::make_pair(masks[i],ticks[i]));
    MarbleButtonReport duplicate{};duplicate.mask=0;duplicate.timestamp=5000;
    assert(!queue.append(&duplicate));
    MarbleButtonReport down{},up{};down.mask=2;down.timestamp=6000;up.mask=0;up.timestamp=6010;
    assert(queue.append(&down));
    // A shutdown release joins the queue while the press is waiting for retry.
    assert(queue.append(&up));assert(queue.head==&down);
    assert(queue.completed()==&down && queue.head==&up);
    assert(queue.completed()==&up && queue.delivered==0);
    // Pre-match policy: hold each distinct edge with its sampling timestamp;
    // coalesce only a repeat of the last queued state; forward each edge once.
    MarbleButtonReports pre;
    MarbleButtonReport edges[7] = {};
    const uint32_t preMasks[] = {2,2,0,4,12,0,2};
    const uint64_t preTicks[] = {10,15,20,30,40,50,60};
    const bool accepted[] = {true,false,true,true,true,true,true};
    for (unsigned i = 0; i < 7; ++i) {
        edges[i].mask = preMasks[i]; edges[i].timestamp = preTicks[i];
        assert(pre.append(&edges[i]) == accepted[i]);
    }
    assert(pre.count == 6);
    const uint64_t expectedTicks[] = {10,20,30,40,50,60};
    const uint32_t expectedMasks[] = {2,0,4,12,0,2};
    for (unsigned i = 0; i < 6; ++i) {
        assert(pre.head && pre.head->mask == expectedMasks[i]);
        assert(pre.head->timestamp == expectedTicks[i]); // original sampling time preserved
        pre.completed();
    }
    assert(!pre.head && pre.count == 0 && pre.delivered == 2 && pre.deliveredOnce);
    // Power-down edge detection used for dark-wake requests.
    MarbleButtonReport powerDown{}; powerDown.mask = 2;
    assert(powerDown.powerDownSince(0));
    assert(!powerDown.powerDownSince(2));
    assert(powerDown.powerDownSince(4)); // power newly pressed while volume was held
    MarbleButtonReport volumeDown{}; volumeDown.mask = 4;
    assert(!volumeDown.powerDownSince(0));
    return 0;
}
