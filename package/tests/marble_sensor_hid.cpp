#include "../MarbleSensorHid.h"
#include <cassert>
#include <cstdio>
#include <cstring>
#include <vector>
using namespace MarbleSensorHid;

struct HidInputItem {
    uint32_t usagePage, usage, reportSize, reportCount, flags;
    int32_t logicalMin, logicalMax;
    uint32_t parentCollectionType, parentUsagePage, parentUsage;
};

struct HidCollection {
    uint32_t type, usagePage, usage;
};

struct ParsedDesc {
    uint32_t appUsagePage = 0, appUsage = 0;
    unsigned totalInputBits = 0;
    int depth = 0;
    bool balanced = true;
    std::vector<HidInputItem> inputs;
};

static ParsedDesc parseDescriptor(const uint8_t *desc, unsigned len) {
    ParsedDesc out;
    uint32_t usagePage = 0, reportSize = 0, reportCount = 0;
    int32_t logicalMin = 0, logicalMax = 0;
    std::vector<uint32_t> usages;
    std::vector<HidCollection> stack;
    for (unsigned i = 0; i < len;) {
        uint8_t prefix = desc[i++];
        unsigned sz = (prefix & 3u) == 3u ? 4u : (prefix & 3u);
        uint8_t type = (prefix >> 2) & 3u;
        uint8_t tag = (prefix >> 4) & 0xfu;
        assert(i + sz <= len);
        uint32_t val = 0;
        for (unsigned b = 0; b < sz; ++b) val |= uint32_t(desc[i + b]) << (8u * b);
        i += sz;
        int32_t sval = int32_t(val);
        if (sz == 1 && (val & 0x80u)) sval |= int32_t(0xffffff00u);
        else if (sz == 2 && (val & 0x8000u)) sval |= int32_t(0xffff0000u);
        if (type == 1) { // Global
            if (tag == 0) usagePage = val;
            else if (tag == 1) logicalMin = sval;
            else if (tag == 2) logicalMax = sval;
            else if (tag == 7) reportSize = val;
            else if (tag == 9) reportCount = val;
        } else if (type == 2) { // Local
            if (tag == 0) usages.push_back(val);
        } else if (type == 0) { // Main
            if (tag == 10) { // Collection
                uint32_t u = usages.empty() ? 0 : usages[0];
                if (stack.empty() && val == 1) {
                    out.appUsagePage = usagePage;
                    out.appUsage = u;
                }
                stack.push_back({val, usagePage, u});
                usages.clear();
            } else if (tag == 12) { // End Collection
                if (stack.empty()) out.balanced = false;
                else stack.pop_back();
                usages.clear();
            } else if (tag == 8) { // Input
                out.totalInputBits += reportSize * reportCount;
                HidCollection parent = stack.empty() ? HidCollection{} : stack.back();
                uint32_t u = usages.empty() ? 0 : usages[0];
                out.inputs.push_back({usagePage, u, reportSize, reportCount, val,
                    logicalMin, logicalMax, parent.type, parent.usagePage, parent.usage});
                usages.clear();
            }
        }
    }
    out.depth = int(stack.size());
    out.balanced = out.balanced && stack.empty();
    return out;
}

int main() {
    assert(axis(0,9807)==-1000 && axis(0,-9807)==1000 && axis(0,0)==0);
    assert(axis(0,INT32_MIN)==32767 && axis(1,INT32_MAX)==32767 && axis(1,-1024)==-1024);
    uint32_t s[kDiagnosticWords]={};s[16]=1;s[28]=s[108]=31;
    int32_t out[3]={};uint64_t t=0;
    for (unsigned i=0;i<4;++i) {
        auto *p=s+80+i*7;
        p[0]=2;p[1]=100;p[2]=1;p[3]=((i==3?1031:1025)<<8)|(i==2?1:3);
        p[4]=i==3?1:i==2?202020:9807;p[5]=uint32_t(-130);p[6]=0;
        assert(!decode(i,s,0,t,out));
        s[32+4*i]=1;
        assert(decode(i,s,0,t,out) && t==(1ull<<32)+100);
        assert(!decode(i,s,t,t,out));
        uint8_t bytes[6]={};encode(i,out,bytes);
        if (i<2) {int16_t xyz[3];memcpy(xyz,bytes,6);assert(xyz[0]==(i?9807:-1000) && xyz[1]==(i?-130:13));}
        if (i==2) {unsigned n=0;memcpy(&n,bytes,4);assert(n==202020);}
        if (i==3) assert(bytes[0]==1);
        p[0]=3;assert(!decode(i,s,0,t,out));p[0]=4;
        p[3]=0;assert(!decode(i,s,0,t,out));
    }
    // Magnetometer uses the fifth sample slot at words 115..121.
    {
        auto *p=s+115;
        p[0]=2;p[1]=200;p[2]=1;p[3]=(1025u<<8)|3;
        p[4]=125;p[5]=uint32_t(-250);p[6]=7;
        s[124]=1;
        assert(decode(4,s,0,t,out) && t==(1ull<<32)+200);
        assert(out[0]==125 && out[1]==-250 && out[2]==7);
        uint8_t bytes[6]={};encode(4,out,bytes);
        int16_t xyz[3];memcpy(xyz,bytes,6);
        assert(xyz[0]==125 && xyz[1]==-250 && xyz[2]==7);
        s[108]=15;
        assert(!decode(4,s,0,t,out));
        s[108]=31;
    }
    const unsigned specCount = sizeof(specs)/sizeof(specs[0]);
    assert(specCount == 5);
    for (unsigned i = 0; i < specCount; ++i) {
        ParsedDesc pd = parseDescriptor(specs[i].desc, specs[i].len);
        assert(pd.balanced && pd.depth == 0);
        assert(pd.appUsagePage == specs[i].page && pd.appUsage == specs[i].usage);
        assert(pd.totalInputBits == specs[i].bytes * 8u);
    }
    ParsedDesc mp = parseDescriptor(specs[4].desc, specs[4].len);
    assert(mp.appUsagePage == 0x20 && mp.appUsage == 0x83 && mp.totalInputBits == 48);
    assert(mp.inputs.size() == 1 && mp.inputs[0].reportSize == 16 &&
           mp.inputs[0].reportCount == 3 && mp.inputs[0].usagePage == 0x20);
    assert(!alsBridgeAllowsSample(true, true, false));
    assert(alsBridgeAllowsSample(true, true, true));
    assert(alsBridgeAllowsSample(false, true, false));
    assert(!alsBridgeAllowsSample(true, false, false));
    // Verify 24B119 IOHIDEventDriver ("HID SensorEvent Driver") personality and
    // IOHIDProximityElementProcessor match: Physical 0x20/0x12 containing a
    // 1-bit Input(Data,Var,Abs) 0x20/0x04B4 (HumanTouchState) button element.
    ParsedDesc pp = parseDescriptor(prox, sizeof prox);
    assert(pp.appUsagePage == 0x20 && pp.appUsage == 0x12);
    assert(pp.totalInputBits == 8);
    bool foundTouchState = false;
    for (const auto &it : pp.inputs) {
        if (it.flags == 2 && it.usagePage == 0x20 && it.usage == 0x04b4) {
            assert(it.parentCollectionType == 0);
            assert(it.parentUsagePage == 0x20 && it.parentUsage == 0x12);
            assert(it.logicalMin == 0 && it.logicalMax == 1);
            assert(it.reportSize == 1 && it.reportCount == 1);
            foundTouchState = true;
        }
    }
    assert(foundTouchState);
    puts("PASS HID conversion, wire bytes, stale data, missing SUID, invalid records, and 24B119 proximity descriptor");
}
