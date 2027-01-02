// SPDX-License-Identifier: BSD-2-Clause-Patent
/* C-only RootHide bootstrap hook dylib injected into System-volume targets.
 *
 * Constructor gates on:
 *   - DISABLE_TWEAKS != 1
 *   - process basename not in the hard-deny list
 *   - __MARBLE_JBROOT is a validated .jbroot-<16 uppercase hex> path
 *   - <jbroot>/.marble-roothide is a root-owned, non-group/other-writable
 *     regular file
 * then dlopens <jbroot>/usr/lib/TweakInject.dylib (RTLD_NOW | RTLD_GLOBAL) and
 * keeps it loaded. Optional diagnostics append to MARBLE_ROOTHIDE_HOOK_LOG.
 *
 * Host tests compile with -DMARBLE_ROOTHIDE_HOOK_TEST and inject getenv/stat/
 * dlopen/progname through marble_roothide_hook_set_ops().
 */
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#define MARBLE_JBROOT_PREFIX     ".jbroot-"
#define MARBLE_JBROOT_PREFIX_LEN 8u
#define MARBLE_JBROOT_NAME_LEN   24u
#define MARBLE_TWEAK_INJECT_PATH "/usr/lib/TweakInject.dylib"

#ifdef MARBLE_ROOTHIDE_HOOK_TEST
typedef struct {
    const char *(*getenv_fn)(const char *name);
    int (*stat_fn)(const char *path, struct stat *st);
    void *(*dlopen_fn)(const char *path, int mode);
    const char *(*progname_fn)(void);
} marble_hook_ops;

static const char *hook_default_getenv(const char *name) { return getenv(name); }
static const char *hook_default_progname(void) { return getprogname(); }

static marble_hook_ops g_hook_ops = {
    hook_default_getenv, stat, dlopen, hook_default_progname,
};

void marble_roothide_hook_set_ops(const marble_hook_ops *ops)
{
    if (ops)
        g_hook_ops = *ops;
}
#else
static const char *hook_getenv(const char *name) { return getenv(name); }
static int hook_stat(const char *path, struct stat *st) { return stat(path, st); }
static void *hook_dlopen(const char *path, int mode) { return dlopen(path, mode); }
static const char *hook_progname(void) { return getprogname(); }
#endif

#ifdef MARBLE_ROOTHIDE_HOOK_TEST
#define hook_getenv g_hook_ops.getenv_fn
#define hook_stat g_hook_ops.stat_fn
#define hook_dlopen g_hook_ops.dlopen_fn
#define hook_progname g_hook_ops.progname_fn
#endif

static void *g_marble_tweak_handle;

static bool hook_hex_nibble(char c, uint8_t *out)
{
    if (c >= '0' && c <= '9') {
        *out = (uint8_t)(c - '0');
        return true;
    }
    if (c >= 'A' && c <= 'F') {
        *out = (uint8_t)(c - 'A' + 10);
        return true;
    }
    return false;
}

static bool hook_valid_name(const char *name)
{
    if (!name || strlen(name) != MARBLE_JBROOT_NAME_LEN)
        return false;
    if (memcmp(name, MARBLE_JBROOT_PREFIX, MARBLE_JBROOT_PREFIX_LEN) != 0)
        return false;
    uint64_t val = 0;
    for (unsigned i = 0; i < 16u; ++i) {
        uint8_t nib = 0;
        if (!hook_hex_nibble(name[MARBLE_JBROOT_PREFIX_LEN + i], &nib))
            return false;
        val = (val << 4) | nib;
    }
    if (val == 0)
        return false;
    uint8_t csum = (uint8_t)(((val >> 8) ^ (val >> 16) ^ (val >> 24) ^
                              (val >> 32) ^ (val >> 40) ^ (val >> 48) ^
                              (val >> 56)) & 0xffu);
    return (uint8_t)(val & 0xffu) == csum;
}

static bool hook_path_has_traversal(const char *path)
{
    for (const char *p = path; *p; ++p) {
        if (p[0] != '/' || p[1] != '.')
            continue;
        if (p[2] == '.' && (p[3] == '/' || p[3] == '\0'))
            return true;
        if (p[2] == '/' || p[2] == '\0')
            return true;
    }
    return false;
}

static bool hook_valid_jbroot(const char *path)
{
    if (!path || path[0] != '/')
        return false;
    if (hook_path_has_traversal(path))
        return false;
    const char *base = strrchr(path, '/');
    if (!base)
        return false;
    return hook_valid_name(base + 1);
}

static bool hook_inject_denied(const char *progname)
{
    static const char *const kDenied[] = {
        "launchd", "amfid", "trustd", "securityd", "configd", "notifyd",
        "logd", "opendirectoryd", "keybagd", "watchdogd", "usermanagerd",
        "GSSCred", "lskdd", "fairplaydeviceidentityd", "adid", "absd",
        "dropbear", "marble-dropbear", "sshd", "irisind", "irisin-install",
        "irisin-cli", "marble-jbroot-setup", "AudioConverterService",
    };
    if (!progname || !progname[0])
        return true;
    for (size_t i = 0; i < sizeof(kDenied) / sizeof(kDenied[0]); ++i) {
        if (strcmp(progname, kDenied[i]) == 0)
            return true;
    }
    return false;
}

static void hook_log(const char *progname, const char *detail)
{
    const char *path = hook_getenv("MARBLE_ROOTHIDE_HOOK_LOG");
    if (!path || !path[0])
        return;
    int fd = open(path, O_WRONLY | O_CREAT | O_APPEND, 0600);
    if (fd < 0)
        return;
    char line[512];
    int n = snprintf(line, sizeof(line), "pid=%d prog=%s %s\n",
                     (int)getpid(), progname ? progname : "?", detail);
    if (n > 0) {
        size_t len = (size_t)n < sizeof(line) ? (size_t)n : sizeof(line) - 1;
        size_t done = 0;
        while (done < len) {
            ssize_t w = write(fd, line + done, len - done);
            if (w < 0) {
                if (errno == EINTR)
                    continue;
                break;
            }
            if (w == 0)
                break;
            done += (size_t)w;
        }
    }
    close(fd);
}

/* Returns 1 when TweakInject was dlopened, 0 when gated off, -1 on failure. */
int marble_roothide_hook_run(void)
{
    const char *progname = hook_progname();
    if (!progname)
        progname = "";

    const char *disabled = hook_getenv("DISABLE_TWEAKS");
    if (disabled && strcmp(disabled, "1") == 0) {
        hook_log(progname, "skip=disable_tweaks");
        return 0;
    }
    if (hook_inject_denied(progname)) {
        hook_log(progname, "skip=denied");
        return 0;
    }
    const char *jbroot = hook_getenv("__MARBLE_JBROOT");
    if (!hook_valid_jbroot(jbroot)) {
        hook_log(progname, "skip=invalid_jbroot");
        return 0;
    }

    char marker[PATH_MAX];
    int n = snprintf(marker, sizeof(marker), "%s/.marble-roothide", jbroot);
    if (n <= 0 || (size_t)n >= sizeof(marker)) {
        hook_log(progname, "skip=marker_path");
        return 0;
    }
    struct stat st;
    if (hook_stat(marker, &st) != 0 || !S_ISREG(st.st_mode) ||
        st.st_uid != 0 || (st.st_mode & (S_IWGRP | S_IWOTH)) != 0) {
        hook_log(progname, "skip=marker");
        return 0;
    }

    char inject[PATH_MAX];
    n = snprintf(inject, sizeof(inject), "%s%s", jbroot, MARBLE_TWEAK_INJECT_PATH);
    if (n <= 0 || (size_t)n >= sizeof(inject)) {
        hook_log(progname, "skip=inject_path");
        return 0;
    }
    void *handle = hook_dlopen(inject, RTLD_NOW | RTLD_GLOBAL);
    if (!handle) {
        hook_log(progname, "dlopen=0");
        return -1;
    }
    g_marble_tweak_handle = handle;
    hook_log(progname, "dlopen=1");
    return 1;
}

__attribute__((constructor))
static void marble_roothide_hook_init(void)
{
    (void)marble_roothide_hook_run();
}
