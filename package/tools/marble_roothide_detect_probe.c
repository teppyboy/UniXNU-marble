// SPDX-License-Identifier: BSD-2-Clause-Patent
/* RootHide detection probe for an uninjected third-party app (slice3 H.2).
 *
 * Prints one machine-readable line per probe:
 *   PROBE <name> <PASS|FAIL|SKIP> <detail>
 * and exits nonzero if any expected hiding/visibility property fails.
 *
 * Modes:
 *   --expect hidden   (default) hiding must be active: sensitive paths absent,
 *                     readdir lists no .jbroot-*, env/csops/bootargs clean.
 *   --expect visible  baseline/fixture view: sensitive paths and .jbroot-*
 *                     entries must be visible.
 * Off-device testing:
 *   --root DIR   prefix all filesystem probes with DIR (simulates /).
 *   MARBLE_PROBE_JBROOT_NAME overrides the candidate .jbroot-* name.
 * Device harness: launch the probe from a real MarbleProbe.app bundle main
 * executable under /private/var/containers/Bundle/Application/<UUID>/ so the
 * kernel clears CS_PLATFORM_BINARY at exec; csops.self stays strict on iOS.
 * --as-mobile drops to mobile(501) when run as root (or accepts an already
 * mobile uid) and fails cleanly otherwise.
 */
#define _DARWIN_C_SOURCE
#include <TargetConditionals.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <sys/sysctl.h>
#include <unistd.h>

#ifndef CS_OPS_STATUS
#define CS_OPS_STATUS 0
#endif
#ifndef CS_PLATFORM_BINARY
#define CS_PLATFORM_BINARY 0x04000000u
#endif

#define DEFAULT_JBROOT ".jbroot-2B41EA74649BD4DF"

static const char *g_root = "";
static int g_pass = 0;
static int g_fail = 0;

static void report(const char *name, bool pass, const char *detail)
{
    printf("PROBE %s %s %s\n", name, pass ? "PASS" : "FAIL", detail);
    if (pass)
        g_pass++;
    else
        g_fail++;
}

static void skip(const char *name, const char *detail)
{
    printf("PROBE %s SKIP %s\n", name, detail);
}

static void prefixed(char *out, size_t cap, const char *abs_path)
{
    if (g_root[0])
        snprintf(out, cap, "%s%s", g_root, abs_path);
    else
        snprintf(out, cap, "%s", abs_path);
}

static bool path_absent(const char *abs_path)
{
    char p[PATH_MAX];
    prefixed(p, sizeof(p), abs_path);
    struct stat st;
    errno = 0;
    if (stat(p, &st) == 0)
        return false;
    if (errno == ENOENT || errno == ENOTDIR)
        return true;
    return false;
}

static bool path_present(const char *abs_path)
{
    char p[PATH_MAX];
    prefixed(p, sizeof(p), abs_path);
    struct stat st;
    return stat(p, &st) == 0;
}

static bool dir_has_jbroot(const char *abs_dir, bool *found)
{
    char p[PATH_MAX];
    prefixed(p, sizeof(p), abs_dir);
    *found = false;
    DIR *d = opendir(p);
    if (!d)
        return false;
    struct dirent *de;
    while ((de = readdir(d)) != NULL) {
        if (strncmp(de->d_name, ".jbroot-", 8) == 0) {
            *found = true;
            break;
        }
    }
    closedir(d);
    return true;
}

static void probe_hidden_dir(const char *label, const char *abs_dir,
                             const char *jbroot_name, bool expect_hidden)
{
    char rel[PATH_MAX];
    snprintf(rel, sizeof(rel), "%s/%s", abs_dir, jbroot_name);
    char p[PATH_MAX];
    prefixed(p, sizeof(p), rel);

    if (!expect_hidden) {
        struct stat st;
        bool ok = (stat(p, &st) == 0);
        report(label, ok, ok ? "visible" : "missing");
        return;
    }

    struct stat st;
    errno = 0;
    bool stat_absent = (stat(p, &st) != 0 && (errno == ENOENT || errno == ENOTDIR));
    errno = 0;
    bool access_absent = (access(p, F_OK) != 0 && (errno == ENOENT || errno == ENOTDIR));
    errno = 0;
    int fd = open(p, O_RDONLY);
    bool open_absent = (fd < 0 && (errno == ENOENT || errno == ENOTDIR));
    if (fd >= 0)
        close(fd);
    bool ok = stat_absent && access_absent && open_absent;
    char detail[256];
    snprintf(detail, sizeof(detail), "stat=%d access=%d open=%d",
             stat_absent, access_absent, open_absent);
    report(label, ok, detail);
}

static void probe_sensitive_path(const char *label, const char *abs_path, bool expect_hidden)
{
    if (expect_hidden) {
        char p[PATH_MAX];
        prefixed(p, sizeof(p), abs_path);
        struct stat st;
        errno = 0;
        bool stat_absent = (stat(p, &st) != 0 && (errno == ENOENT || errno == ENOTDIR));
        errno = 0;
        bool access_absent = (access(p, F_OK) != 0 && (errno == ENOENT || errno == ENOTDIR));
        report(label, stat_absent && access_absent, stat_absent && access_absent ? "hidden" : "leaked");
    } else {
        bool present = path_present(abs_path);
        report(label, present, present ? "visible" : "missing");
    }
}

extern int csops(pid_t pid, unsigned int ops, void *useraddr, size_t usersize);

int main(int argc, char **argv)
{
    bool expect_hidden = true;
    bool as_mobile = false;
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--expect") == 0 && i + 1 < argc) {
            const char *v = argv[++i];
            if (strcmp(v, "hidden") == 0) expect_hidden = true;
            else if (strcmp(v, "visible") == 0) expect_hidden = false;
            else { fprintf(stderr, "bad --expect: %s\n", v); return 2; }
        } else if (strcmp(argv[i], "--root") == 0 && i + 1 < argc) {
            g_root = argv[++i];
        } else if (strcmp(argv[i], "--as-mobile") == 0) {
            as_mobile = true;
        } else {
            fprintf(stderr, "usage: %s [--expect hidden|visible] [--root DIR] [--as-mobile]\n", argv[0]);
            return 2;
        }
    }
    if (as_mobile) {
        uid_t uid = getuid();
        uid_t euid = geteuid();
        if (uid == 0 || euid == 0) {
            if (setgid(501) != 0 || setuid(501) != 0) {
                fprintf(stderr, "drop to mobile(501) failed: %s\n", strerror(errno));
                return 2;
            }
        } else if (uid != 501 || euid != 501) {
            fprintf(stderr, "drop to mobile(501) requires root or uid 501 (uid=%d euid=%d)\n",
                    (int)uid, (int)euid);
            return 2;
        }
    }

    const char *env_name = getenv("MARBLE_PROBE_JBROOT_NAME");
    const char *jbroot_name = (env_name && env_name[0]) ? env_name : DEFAULT_JBROOT;

    /* Candidate .jbroot names: configured/default plus any discovered entry. */
    char candidates[4][64];
    size_t candidate_count = 0;
    snprintf(candidates[candidate_count++], sizeof(candidates[0]), "%s", jbroot_name);
    static const char *const container_dirs[] = {
        "/private/var/containers/Bundle/Application",
        "/private/var/mobile/Containers/Shared/AppGroup",
    };
    for (size_t i = 0; i < sizeof(container_dirs) / sizeof(container_dirs[0]); i++) {
        char dp[PATH_MAX];
        prefixed(dp, sizeof(dp), container_dirs[i]);
        DIR *d = opendir(dp);
        if (!d)
            continue;
        struct dirent *de;
        while ((de = readdir(d)) != NULL) {
            if (strncmp(de->d_name, ".jbroot-", 8) == 0 && candidate_count < 4) {
                bool seen = false;
                for (size_t c = 0; c < candidate_count; c++) {
                    if (strcmp(candidates[c], de->d_name) == 0) seen = true;
                }
                if (!seen)
                    snprintf(candidates[candidate_count++], sizeof(candidates[0]), "%s", de->d_name);
            }
        }
        closedir(d);
    }

    /* F1: Bundle/Application and AppGroup .jbroot-* probes. */
    for (size_t i = 0; i < sizeof(container_dirs) / sizeof(container_dirs[0]); i++) {
        for (size_t c = 0; c < candidate_count; c++) {
            char label[128];
            snprintf(label, sizeof(label), "path.%s.%s",
                     i == 0 ? "bundle" : "appgroup", candidates[c]);
            probe_hidden_dir(label, container_dirs[i], candidates[c], expect_hidden);
        }
    }

    /* F1: fixed sensitive paths. */
    static const struct { const char *label; const char *path; } sensitive[] = {
        { "path.db_marble", "/private/var/db/marble" },
        { "path.ngpu_jbroot", "/private/var/ngpu/jbroot" },
        { "path.var_jb", "/var/jb" },
        { "path.private_var_jb", "/private/var/jb" },
        { "path.tmp_bin", "/tmp/bin" },
        { "path.tmp_usr_bin", "/tmp/usr/bin" },
    };
    for (size_t i = 0; i < sizeof(sensitive) / sizeof(sensitive[0]); i++)
        probe_sensitive_path(sensitive[i].label, sensitive[i].path, expect_hidden);

    /* Always absent on stock and RootHide images. */
    bool sileo_absent = path_absent("/Applications/Sileo.app");
    report("path.sileo_absent", sileo_absent, sileo_absent ? "absent" : "present");
    bool dot_jbroot_absent = path_absent("/.jbroot");
    report("path.dot_jbroot_absent", dot_jbroot_absent, dot_jbroot_absent ? "absent" : "present");

    /* F2: readdir listing of Bundle/Application and AppGroup. */
    for (size_t i = 0; i < sizeof(container_dirs) / sizeof(container_dirs[0]); i++) {
        char label[64];
        snprintf(label, sizeof(label), "readdir.%s", i == 0 ? "bundle" : "appgroup");
        bool found = false;
        bool readable = dir_has_jbroot(container_dirs[i], &found);
        if (!readable) {
            if (expect_hidden)
                report(label, true, "dir missing");
            else
                report(label, false, "dir missing");
        } else if (expect_hidden) {
            report(label, !found, found ? ".jbroot-* listed" : "no .jbroot-*");
        } else {
            report(label, found, found ? ".jbroot-* listed" : "no .jbroot-*");
        }
    }

    /* F4: environment of an uninjected process. */
    const char *dyld = getenv("DYLD_INSERT_LIBRARIES");
    const char *jbenv = getenv("__MARBLE_JBROOT");
    report("env.dyld_insert", dyld == NULL, dyld ? "present" : "null");
    report("env.marble_jbroot", jbenv == NULL, jbenv ? "present" : "null");

    /* F8: self code-signing status. */
    {
        uint32_t status = 0;
        int rc = csops(getpid(), CS_OPS_STATUS, &status, sizeof(status));
        if (rc != 0) {
            skip("csops.self", "csops unavailable");
        } else {
            bool platform = (status & CS_PLATFORM_BINARY) != 0;
#if TARGET_OS_IPHONE
            report("csops.self", !platform, platform ? "platform-bit-set" : "no-platform-bit");
#else
            /* macOS host marks ordinary toolchain binaries as platform; only
             * the device expectation is meaningful for this probe. */
            report("csops.self", true, platform ? "host-platform-bit-informational" : "no-platform-bit");
#endif
        }
    }

    /* F9: kern.bootargs exposure (informational skip if unreadable). */
    {
        size_t len = 0;
        if (sysctlbyname("kern.bootargs", NULL, &len, NULL, 0) != 0 || len == 0) {
            skip("sysctl.bootargs", "unreadable");
        } else {
            char *buf = (char *)calloc(1, len + 1);
            if (!buf || sysctlbyname("kern.bootargs", buf, &len, NULL, 0) != 0) {
                free(buf);
                skip("sysctl.bootargs", "unreadable");
            } else {
                buf[len] = '\0';
                bool leak = strstr(buf, "marble-roothide") != NULL ||
                            strstr(buf, "appsync") != NULL;
                if (expect_hidden)
                    report("sysctl.bootargs", !leak, leak ? "policy-flag-visible" : "clean");
                else
                    report("sysctl.bootargs", true, leak ? "policy-flag-visible" : "clean");
                free(buf);
            }
        }
    }

    /* F3: mount sources must not expose .jbroot paths. */
    {
        int count = getfsstat(NULL, 0, MNT_NOWAIT);
        if (count < 0) {
            skip("mount.sources", "getfsstat failed");
        } else {
            struct statfs *buf = (struct statfs *)calloc((size_t)count, sizeof(*buf));
            if (!buf) {
                skip("mount.sources", "alloc failed");
            } else {
                int got = getfsstat(buf, (int)((size_t)count * sizeof(*buf)), MNT_NOWAIT);
                bool leak = false;
                for (int i = 0; i < got; i++) {
                    if (strstr(buf[i].f_mntfromname, ".jbroot-") != NULL ||
                        strstr(buf[i].f_mntonname, ".jbroot-") != NULL)
                        leak = true;
                }
                free(buf);
                report("mount.sources", !leak, leak ? ".jbroot-visible" : "clean");
            }
        }
    }

    printf("PROBE_SUMMARY pass=%d fail=%d mode=%s\n", g_pass, g_fail,
           expect_hidden ? "hidden" : "visible");
    return g_fail == 0 ? 0 : 1;
}
