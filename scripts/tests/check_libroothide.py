#!/usr/bin/env python3
"""Host ASan/UBSan check for package/roothide/libroothide.mm ABI and behavior."""
import os
import subprocess
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / 'package/roothide/libroothide.mm'
L8_COMMON = Path(os.environ.get('MARBLE_L8_COMMON', str(REPO / 'outputs/UniXNU_marble/build/first-boot/goal-research-tracks45/repos/Liter8/device/common')))

HARNESS = r'''
#import <Foundation/Foundation.h>
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <string>

extern "C" {
unsigned long long jbrand(void);
const char *jbroot(const char *path);
const char *rootfs(const char *path);
const char *jbroot_alloc(const char *path);
const char *jbrootat_alloc(int fd, const char *path);
const char *rootfs_alloc(const char *path);
}
NSString *jbroot(NSString *path);
NSString *rootfs(NSString *path);
std::string jbroot(std::string path);
std::string rootfs(std::string path);

int main(void) {
    // On host without a live .jbroot-<16HEX> container, all functions must fail safe without crashing.
    assert(jbrand() == 0);
    assert(strcmp(jbroot("/usr/lib/foo"), "/usr/lib/foo") == 0);
    assert(strcmp(rootfs("/usr/lib/foo"), "/usr/lib/foo") == 0);
    const char *a = jbroot_alloc("/bin/sh");
    assert(a && strcmp(a, "/bin/sh") == 0);
    free((void *)a);
    const char *b = rootfs_alloc("/bin/sh");
    assert(b && strcmp(b, "/bin/sh") == 0);
    free((void *)b);
    const char *c = jbrootat_alloc(-1, "/tmp/x");
    assert(c && strcmp(c, "/tmp/x") == 0);
    free((void *)c);
    assert(jbroot(std::string("/etc/hosts")) == "/etc/hosts");
    assert(rootfs(std::string("/etc/hosts")) == "/etc/hosts");
    @autoreleasepool {
        assert([jbroot(@"/var/mobile") isEqualToString:@"/var/mobile"]);
        assert([rootfs(@"/var/mobile") isEqualToString:@"/var/mobile"]);
        assert([jbroot((NSString *)nil) isEqualToString:@""]);
    }
    assert(jbroot((const char *)NULL) == NULL);
    assert(rootfs((const char *)NULL) == NULL);
    assert(jbroot_alloc(NULL) == NULL);
    assert(rootfs_alloc(NULL) == NULL);
    assert(jbrootat_alloc(0, NULL) == NULL);
    // Repeated TLS ring calls must stay valid and bounded.
    for (int i = 0; i < 32; ++i) {
        const char *p = jbroot("/usr/bin/true");
        assert(p && strcmp(p, "/usr/bin/true") == 0);
    }
    puts("PASS: libroothide host ASan/UBSan + ABI checks");
    return 0;
}
'''

PARSER_HARNESS = r'''
#include <assert.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

__PARSER_BLOCK__

static void write_file(const char *path, const char *text) {
    int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC, 0600);
    assert(fd >= 0);
    ssize_t n = write(fd, text, strlen(text));
    assert(n == (ssize_t)strlen(text));
    close(fd);
}

int main(void) {
    uint64_t val = 0;
    assert(marble_jbrand_parse_text("1122334455667700", 16, &val) == 0);
    assert(val == 0x1122334455667700ULL);
    assert(marble_jbrand_parse_text("1122334455667700\n", 17, &val) == 0);
    assert(marble_jbrand_parse_text("1122334455667700\r\n", 18, &val) == 0);
    // Lowercase, wrong checksum, zero, wrong length, trailing garbage all reject.
    assert(marble_jbrand_parse_text("112233445566770a", 16, &val) != 0);
    assert(marble_jbrand_parse_text("1122334455667701", 16, &val) != 0);
    assert(marble_jbrand_parse_text("0000000000000000", 16, &val) != 0);
    assert(marble_jbrand_parse_text("112233445566770", 15, &val) != 0);
    assert(marble_jbrand_parse_text("1122334455667700 ", 17, &val) != 0);

    char dir[] = "/tmp/libroothide-jbrand-XXXXXX";
    assert(mkdtemp(dir) != NULL);
    char path[512];
    snprintf(path, sizeof(path), "%s/jbrand", dir);
    write_file(path, "1122334455667700\n");
    assert(marble_jbrand_read_file(path, &val) == 0);
    assert(val == 0x1122334455667700ULL);
    // Missing file rejects.
    snprintf(path, sizeof(path), "%s/missing", dir);
    assert(marble_jbrand_read_file(path, &val) != 0);
    // Symlink must be refused (O_NOFOLLOW).
    char link_path[512];
    snprintf(link_path, sizeof(link_path), "%s/link", dir);
    char real_path[512];
    snprintf(real_path, sizeof(real_path), "%s/jbrand", dir);
    assert(symlink(real_path, link_path) == 0);
    assert(marble_jbrand_read_file(link_path, &val) != 0);
    puts("PASS: jbrand file parser checks");
    return 0;
}
'''


def test_jbrand_parser():
    src = SRC.read_text()
    begin = src.index('// BEGIN marble_jbrand_parser')
    end = src.index('// END marble_jbrand_parser') + len('// END marble_jbrand_parser')
    block = src[begin:end]
    with tempfile.TemporaryDirectory(prefix='test-jbrand-parser-') as td:
        tmp = Path(td)
        harness = tmp / 'parser_test.cpp'
        exe = tmp / 'parser_test'
        harness.write_text(PARSER_HARNESS.replace('__PARSER_BLOCK__', block))
        subprocess.run([
            'xcrun', 'clang++', '-std=c++17', '-Wall', '-Wextra', '-Werror',
            str(harness), '-o', str(exe),
        ], check=True)
        subprocess.run([str(exe)], check=True)


def main():
    test_jbrand_parser()
    if not (L8_COMMON / 'l8_jbroot.h').is_file():
        print('SKIP: l8_jbroot.h not staged locally')
        return
    with tempfile.TemporaryDirectory(prefix='test-libroothide-') as td:
        tmp = Path(td)
        harness = tmp / 'harness.mm'
        exe = tmp / 'test_libroothide'
        harness.write_text(HARNESS)
        subprocess.run([
            'xcrun', 'clang++', '-std=c++17', '-fobjc-arc',
            '-Wall', '-Wextra', '-Werror', '-fsanitize=address,undefined',
            '-I', str(L8_COMMON),
            str(SRC), str(harness),
            '-framework', 'Foundation', '-o', str(exe),
        ], check=True)
        env = dict(os.environ, ASAN_OPTIONS='detect_leaks=0')
        subprocess.run([str(exe)], check=True, env=env)
        # Also verify exported symbol names on macOS slice match libroothide.tbd.
        want = {
            '__Z6jbrootNSt3__112basic_stringIcNS_11char_traitsIcEENS_9allocatorIcEEEE',
            '__Z6jbrootP8NSString',
            '__Z6rootfsNSt3__112basic_stringIcNS_11char_traitsIcEENS_9allocatorIcEEEE',
            '__Z6rootfsP8NSString',
            '_jbrand', '_jbroot', '_jbroot_alloc', '_jbrootat_alloc', '_rootfs', '_rootfs_alloc',
        }
        out = subprocess.check_output(['nm', '-gU', str(exe)], text=True)
        got = {ln.split()[-1] for ln in out.splitlines() if ln.strip()}
        missing = want - got
        assert not missing, f'missing symbols: {missing}'
        print('PASS: all 10 libroothide.tbd symbols exported')

if __name__ == '__main__':
    main()
