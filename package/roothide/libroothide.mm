// SPDX-License-Identifier: MIT
// Universal libroothide.dylib ABI implementation backed by l8_jbroot.h.
// Provides the 10 symbols required by ElleKit RootHide (TweakInject.dylib,
// MobileSafety.dylib, libinjector.dylib) without hardcoded /var/jb paths.
#import <Foundation/Foundation.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <string>
#include <sys/syslimits.h>

#include "l8_jbroot.h"

#ifndef MARBLE_JBROOT_FILE
#define MARBLE_JBROOT_FILE "/private/var/db/marble/jbrand"
#endif

static pthread_once_t g_init_once = PTHREAD_ONCE_INIT;
static char g_jbroot_prefix[PATH_MAX];
static uint64_t g_jbrand_value = 0;

// BEGIN marble_jbrand_parser
/* Parse a persisted /private/var/db/marble/jbrand file: exactly 16 uppercase
 * hex digits (optional trailing CR/LF), nonzero, low byte = XOR of bytes 1..7. */
static int marble_jbrand_parse_text(const char *buf, size_t len, uint64_t *out) {
    if (!buf || !out) return -1;
    while (len > 0 && (buf[len - 1] == '\n' || buf[len - 1] == '\r')) {
        len--;
    }
    if (len != 16) return -1;
    uint64_t val = 0;
    for (size_t i = 0; i < 16; i++) {
        char c = buf[i];
        uint64_t nibble;
        if (c >= '0' && c <= '9') {
            nibble = (uint64_t)(c - '0');
        } else if (c >= 'A' && c <= 'F') {
            nibble = (uint64_t)(c - 'A' + 10);
        } else {
            return -1;
        }
        val = (val << 4) | nibble;
    }
    if (val == 0) return -1;
    uint8_t csum = (uint8_t)(((val >> 8) ^ (val >> 16) ^ (val >> 24) ^
                              (val >> 32) ^ (val >> 40) ^ (val >> 48) ^
                              (val >> 56)) & 0xFFu);
    if ((uint8_t)(val & 0xFFu) != csum) return -1;
    *out = val;
    return 0;
}

static int marble_jbrand_read_file(const char *path, uint64_t *out) {
    if (!path || !out) return -1;
    int fd = open(path, O_RDONLY | O_NOFOLLOW);
    if (fd < 0) return -1;
    char buf[64];
    ssize_t n = read(fd, buf, sizeof(buf));
    close(fd);
    if (n <= 0 || (size_t)n >= sizeof(buf)) return -1;
    return marble_jbrand_parse_text(buf, (size_t)n, out);
}
// END marble_jbrand_parser

static void init_jbroot_state(void) {
    uint64_t persisted = 0;
    if (marble_jbrand_read_file(MARBLE_JBROOT_FILE, &persisted) == 0) {
        snprintf(g_jbroot_prefix, sizeof(g_jbroot_prefix),
                 "/private/var/containers/Bundle/Application/.jbroot-%016llX",
                 (unsigned long long)persisted);
        g_jbrand_value = persisted;
        return;
    }
    char found[PATH_MAX];
    int is_rh = 0;
    if (l8_jbroot_from_dso((const void *)&init_jbroot_state, found, sizeof(found), &is_rh) == 0 && is_rh) {
        strlcpy(g_jbroot_prefix, found, sizeof(g_jbroot_prefix));
    } else if (l8_jbroot_discover(found, sizeof(found), &is_rh) == 0 && is_rh) {
        strlcpy(g_jbroot_prefix, found, sizeof(g_jbroot_prefix));
    } else {
        g_jbroot_prefix[0] = '\0';
        return;
    }
    char base[L8_JBROOT_NAME_LEN + 1];
    if (l8_jbroot_basename(g_jbroot_prefix, base, sizeof(base)) == 0) {
        uint64_t val = 0;
        if (l8_jbroot_is_valid_name(base, &val)) {
            g_jbrand_value = val;
        }
    }
}

static const char *cached_prefix(void) {
    pthread_once(&g_init_once, init_jbroot_state);
    return g_jbroot_prefix;
}

static int strip_jbroot_prefix(const char *path, const char *prefix, char *out, size_t out_sz) {
    if (!path || !out || out_sz == 0) return -1;
    if (prefix && prefix[0] != '\0') {
        size_t plen = strlen(prefix);
        if (strncmp(path, prefix, plen) == 0 && (path[plen] == '\0' || path[plen] == '/')) {
            const char *tail = path[plen] ? path + plen : "/";
            return strlcpy(out, tail, out_sz) < out_sz ? 0 : -1;
        }
    }
    return strlcpy(out, path, out_sz) < out_sz ? 0 : -1;
}

static const char *cache_copy(const char *s) {
    if (!s) return NULL;
    // Match libroothide's "auto cache" contract using bounded TLS ring slots.
    static _Thread_local char slots[8][PATH_MAX];
    static _Thread_local unsigned cursor = 0;
    size_t len = strlen(s);
    if (len >= PATH_MAX) return NULL;
    char *dst = slots[cursor++ & 7u];
    memcpy(dst, s, len + 1);
    return dst;
}

extern "C" {

__attribute__((visibility("default")))
unsigned long long jbrand(void) {
    (void)cached_prefix();
    return (unsigned long long)g_jbrand_value;
}

__attribute__((visibility("default")))
const char *jbroot_alloc(const char *path) {
    if (!path) return NULL;
    const char *prefix = cached_prefix();
    if (!prefix[0]) return strdup(path);
    size_t plen = strlen(prefix);
    if (strncmp(path, prefix, plen) == 0 && (path[plen] == '\0' || path[plen] == '/')) {
        return strdup(path);
    }
    char buf[PATH_MAX];
    if (l8_jbroot_join(buf, sizeof(buf), prefix, path) != 0) {
        return strdup(path);
    }
    return strdup(buf);
}

__attribute__((visibility("default")))
const char *jbrootat_alloc(int fd, const char *path) {
    if (!path) return NULL;
    if (path[0] == '/' || fd < 0) return jbroot_alloc(path);
    char dir[PATH_MAX];
    if (fcntl(fd, F_GETPATH, dir) != 0) return jbroot_alloc(path);
    char joined[PATH_MAX];
    int n = snprintf(joined, sizeof(joined), "%s/%s", dir, path);
    if (n <= 0 || (size_t)n >= sizeof(joined)) return NULL;
    return jbroot_alloc(joined);
}

__attribute__((visibility("default")))
const char *rootfs_alloc(const char *path) {
    if (!path) return NULL;
    char buf[PATH_MAX];
    if (strip_jbroot_prefix(path, cached_prefix(), buf, sizeof(buf)) != 0) {
        return strdup(path);
    }
    return strdup(buf);
}

__attribute__((visibility("default")))
const char *jbroot(const char *path) {
    if (!path) return NULL;
    const char *allocated = jbroot_alloc(path);
    if (!allocated) return NULL;
    const char *cached = cache_copy(allocated);
    free((void *)allocated);
    return cached;
}

__attribute__((visibility("default")))
const char *rootfs(const char *path) {
    if (!path) return NULL;
    const char *allocated = rootfs_alloc(path);
    if (!allocated) return NULL;
    const char *cached = cache_copy(allocated);
    free((void *)allocated);
    return cached;
}

} // extern "C"

__attribute__((visibility("default")))
NSString *jbroot(NSString *path) {
    if (!path) return @"";
    const char *res = jbroot_alloc(path.UTF8String);
    if (!res) return path;
    NSString *out = [NSString stringWithUTF8String:res] ?: path;
    free((void *)res);
    return out;
}

__attribute__((visibility("default")))
NSString *rootfs(NSString *path) {
    if (!path) return @"";
    const char *res = rootfs_alloc(path.UTF8String);
    if (!res) return path;
    NSString *out = [NSString stringWithUTF8String:res] ?: path;
    free((void *)res);
    return out;
}

__attribute__((visibility("default")))
std::string jbroot(std::string path) {
    const char *res = jbroot_alloc(path.c_str());
    if (!res) return path;
    std::string out(res);
    free((void *)res);
    return out;
}

__attribute__((visibility("default")))
std::string rootfs(std::string path) {
    const char *res = rootfs_alloc(path.c_str());
    if (!res) return path;
    std::string out(res);
    free((void *)res);
    return out;
}
