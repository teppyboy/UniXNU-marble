// SPDX-License-Identifier: BSD-2-Clause-Patent
#include "../MarbleSensorThermal.h"
#include <cassert>
#include <cstdio>
#include <fstream>
#include <sstream>
#include <string>
#include <vector>
using namespace MarbleSensorThermal;

static std::vector<std::string> splitLines(const std::string &text) {
    std::vector<std::string> lines;
    std::string line;
    std::istringstream in(text);
    while (std::getline(in, line)) lines.push_back(line);
    return lines;
}

int main(int argc, char **argv) {
    assert(argc == 2);
    std::ifstream f(argv[1]);
    assert(f.good());
    std::stringstream buffer;
    buffer << f.rdbuf();
    const auto lines = splitLines(buffer.str());
    assert(ZoneCount == 32);
    unsigned start = 0, end = 0;
    for (unsigned i = 0; i < lines.size(); ++i) {
        if (lines[i].find("thermal_zones: thermal-zones {") != std::string::npos) start = i + 1;
        if (start && !end && i + 1 > start && lines[i].find("\t\t};") == 0) { end = i + 1; break; }
    }
    assert(start && end > start);
    std::vector<std::string> local;
    std::string current;
    for (unsigned i = start; i < end; ++i) {
        const auto &line = lines[i];
        if (line.rfind("\t\t\t", 0) == 0 && line.size() > 3 && line.find(" {") != std::string::npos &&
            line.find("\t\t\t\t") != 0) {
            current = line.substr(3, line.find(" {") - 3);
        }
        const auto pos = line.find("thermal-sensors = <0x");
        if (pos != std::string::npos && !current.empty()) {
            const auto a = line.find('<', pos);
            const auto c = line.find('>', a);
            const auto b = line.find(' ', a);
            if (b == std::string::npos || b > c) continue;
            const std::string phandle = line.substr(a + 1, b - a - 1);
            const unsigned channel = unsigned(std::stoul(line.substr(b + 1, c - b - 1), nullptr, 16));
            if (phandle == "0x5d" || phandle == "0x6b") local.push_back(current + ":" + phandle + ":" + std::to_string(channel));
        }
    }
    assert(local.size() == ZoneCount);
    for (unsigned i = 0; i < ZoneCount; ++i) {
        const auto &z = kZones[i];
        const auto &line = lines[z.dts_line - 1];
        assert(line.find(z.name) != std::string::npos && line.find("{") != std::string::npos);
        const std::string expect = std::string(z.name) + ":" + (z.controller ? "0x6b" : "0x5d") + ":" +
                                   std::to_string(z.channel);
        assert(local[i] == expect);
        assert(find(z.name) == int(i));
    }
    assert(find("mag") == -1);
    int32_t out[ZoneCount] = {};
    read(out, [](unsigned controller, unsigned channel) -> int32_t {
        return int32_t(controller * 100 + channel);
    });
    for (unsigned i = 0; i < ZoneCount; ++i)
        assert(out[i] == int32_t(kZones[i].controller * 100 + kZones[i].channel));
    read(out, nullptr);
    for (unsigned i = 0; i < ZoneCount; ++i) assert(out[i] == Invalid);
    puts("PASS 32 local TSENS thermal zones match marble_live.dts names, lines, controllers and channels");
}
