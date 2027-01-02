// SPDX-License-Identifier: BSD-2-Clause-Patent
/* Minimal RootHide probe app executable (Track 4 fixture 1).
 *
 * Plain C, libSystem only, no entitlements. Prints machine-readable lines:
 *   PROBE <name> <PASS|FAIL|SKIP> <detail>
 *   PROBE_SUMMARY pass=N fail=M mode=<hidden|visible>
 * and exits 0 iff fail == 0 (2 for usage errors).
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
#include <sys/wait.h>
#include <unistd.h>

#ifndef CS_OPS_STATUS
#define CS_OPS_STATUS 0
#endif
#ifndef CS_PLATFORM_BINARY
#define CS_PLATFORM_BINARY 0x04000000u
#endif

#define DEFAULT_JBROOT_NAME ".jbroot-E8E445A591C0D16C"
#define MAX_LOG_LINE 1024

static const char *g_root = "";
static const char *g_log_path = NULL;
static bool g_expect_hidden = true;
static bool g_expect_tweak = false;
static int g_pass = 0;
static int g_fail = 0;

static void emit_line(const char *line)
{
    printf("%s\n", line);
    fflush(stdout);
    if (g_log_path && g_log_path[0]) {
        int fd = open(g_log_path, O_WRONLY | O_CREAT | O_APPEND, 0644);
        if (fd >= 0) {
            size_t len = strlen(line);
            ssize_t ignored = write(fd, line, len);
            if (ignored >= 0) {
                char nl = '\n';
                ignored = write(fd, &nl, 1);
            }
            (void)ignored;
            close(fd);
        }
    }
}

static void report(const char *name, bool pass, const char *detail)
{
    char line[MAX_LOG_LINE];
    snprintf(line, sizeof(line), "PROBE %s %s %s", name, pass ? "PASS" : "FAIL", detail);
    emit_line(line);
    if (pass)
        g_pass++;
    else
        g_fail++;
}

static void skip(const char *name, const char *detail)
{
    char line[MAX_LOG_LINE];
    snprintf(line, sizeof(line), "PROBE %s SKIP %s", name, detail);
    emit_line(line);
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
    return errno == ENOENT || errno == ENOTDIR;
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
             stat_absent ? 1 : 0, access_absent ? 1 : 0, open_absent ? 1 : 0);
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
        bool ok = stat_absent && access_absent;
        report(label, ok, ok ? "hidden" : "leaked");
    } else {
        bool present = path_present(abs_path);
        report(label, present, present ? "visible" : "missing");
    }
}

static const char *env_or_null(const char *name)
{
    const char *v = getenv(name);
    return (v && v[0]) ? v : NULL;
}

static void probe_tweak_marker(void)
{
    char path[PATH_MAX];
    const char *env = env_or_null("MARBLE_TWEAK_LOG");
    if (env) {
        snprintf(path, sizeof(path), "%s", env);
    } else {
        char base[PATH_MAX];
        const char *tmp = env_or_null("TMPDIR");
        if (tmp) {
            if (tmp[strlen(tmp) - 1] == '/')
                snprintf(base, sizeof(base), "%smarble-roothide-tweak.log", tmp);
            else
                snprintf(base, sizeof(base), "%s/marble-roothide-tweak.log", tmp);
        } else {
            snprintf(base, sizeof(base), "/tmp/marble-roothide-tweak.log");
        }
        if (g_root[0])
            snprintf(path, sizeof(path), "%s%s", g_root, base);
        else
            snprintf(path, sizeof(path), "%s", base);
    }

    FILE *f = fopen(path, "r");
    if (!f) {
        if (g_expect_tweak)
            report("tweak.marker", false, "absent");
        else
            skip("tweak.marker", "absent");
        return;
    }
    char line[256];
    bool found = false;
    char detail[200] = "";
    while (fgets(line, sizeof(line), f) != NULL) {
        if (strstr(line, "TWEAK ") != NULL) {
            found = true;
            size_t n = strlen(line);
            while (n > 0 && (line[n - 1] == '\n' || line[n - 1] == '\r'))
                line[--n] = '\0';
            snprintf(detail, sizeof(detail), "present:%s", line);
            break;
        }
    }
    fclose(f);
    if (found)
        report("tweak.marker", true, detail);
    else if (g_expect_tweak)
        report("tweak.marker", false, "present-no-marker");
    else
        skip("tweak.marker", "present-no-marker");
}

static void probe_fork_waitpid(void)
{
    fflush(stdout);
    fflush(stderr);
    pid_t pid = fork();
    if (pid < 0) {
        report("fork.waitpid", false, "fork-failed");
        return;
    }
    if (pid == 0) {
        _exit(0);
    }
    int status = 0;
    pid_t got;
    do {
        got = waitpid(pid, &status, 0);
    } while (got < 0 && errno == EINTR);
    if (got != pid) {
        report("fork.waitpid", false, "waitpid-failed");
        return;
    }
    bool ok = WIFEXITED(status) && WEXITSTATUS(status) == 0;
    report("fork.waitpid", ok, ok ? "child-exited-0" : "child-status-bad");
}

extern int csops(pid_t pid, unsigned int ops, void *useraddr, size_t usersize);

int main(int argc, char **argv)
{
    const char *jbroot_name = NULL;
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--expect") == 0 && i + 1 < argc) {
            const char *v = argv[++i];
            if (strcmp(v, "hidden") == 0)
                g_expect_hidden = true;
            else if (strcmp(v, "visible") == 0)
                g_expect_hidden = false;
            else {
                fprintf(stderr, "bad --expect: %s\n", v);
                return 2;
            }
        } else if (strcmp(argv[i], "--root") == 0 && i + 1 < argc) {
            g_root = argv[++i];
        } else if (strcmp(argv[i], "--jbroot-name") == 0 && i + 1 < argc) {
            jbroot_name = argv[++i];
        } else if (strcmp(argv[i], "--expect-tweak") == 0) {
            g_expect_tweak = true;
        } else if (strcmp(argv[i], "--out") == 0 && i + 1 < argc) {
            g_log_path = argv[++i];
        } else {
            fprintf(stderr,
                    "usage: %s [--expect hidden|visible] [--root DIR] "
                    "[--jbroot-name NAME] [--expect-tweak] [--out PATH]\n",
                    argv[0]);
            return 2;
        }
    }

    if (!jbroot_name || !jbroot_name[0]) {
        const char *env = env_or_null("MARBLE_PROBE_JBROOT_NAME");
        jbroot_name = env ? env : DEFAULT_JBROOT_NAME;
    }

    if (!g_log_path || !g_log_path[0]) {
        const char *env = env_or_null("MARBLE_PROBE_OUT");
        if (env) {
            g_log_path = env;
        } else {
            static char default_log[PATH_MAX];
            const char *tmp = env_or_null("TMPDIR");
            if (tmp) {
                if (tmp[strlen(tmp) - 1] == '/')
                    snprintf(default_log, sizeof(default_log),
                             "%smarble-roothide-probe-app.log", tmp);
                else
                    snprintf(default_log, sizeof(default_log),
                             "%s/marble-roothide-probe-app.log", tmp);
            } else {
                snprintf(default_log, sizeof(default_log),
                         "/tmp/marble-roothide-probe-app.log");
            }
            g_log_path = default_log;
        }
    }

    /* (a) csops.self: non-platform user app must not carry platform bit. */
    {
        uint32_t status = 0;
        int rc = csops(getpid(), CS_OPS_STATUS, &status, sizeof(status));
        if (rc != 0) {
            skip("csops.self", "csops unavailable");
        } else {
            bool platform = (status & CS_PLATFORM_BINARY) != 0;
#if TARGET_OS_IPHONE && !defined(MARBLE_PROBE_HOST)
            report("csops.self", !platform,
                   platform ? "platform-bit-set" : "no-platform-bit");
#else
            report("csops.self", true,
                   platform ? "host-platform-bit-informational" : "no-platform-bit");
#endif
        }
    }

    /* (b) RootHide hiding/visibility. */
    static const char *const container_dirs[] = {
        "/private/var/containers/Bundle/Application",
        "/private/var/mobile/Containers/Shared/AppGroup",
    };
    for (size_t i = 0; i < sizeof(container_dirs) / sizeof(container_dirs[0]); i++) {
        char label[128];
        snprintf(label, sizeof(label), "path.%s.%s",
                 i == 0 ? "bundle" : "appgroup", jbroot_name);
        probe_hidden_dir(label, container_dirs[i], jbroot_name, g_expect_hidden);
    }

    static const struct { const char *label; const char *path; } sensitive[] = {
        { "path.db_marble", "/private/var/db/marble" },
        { "path.ngpu_jbroot", "/private/var/ngpu/jbroot" },
        { "path.var_jb", "/var/jb" },
        { "path.private_var_jb", "/private/var/jb" },
        { "path.tmp_bin", "/tmp/bin" },
        { "path.tmp_usr_bin", "/tmp/usr/bin" },
    };
    for (size_t i = 0; i < sizeof(sensitive) / sizeof(sensitive[0]); i++)
        probe_sensitive_path(sensitive[i].label, sensitive[i].path, g_expect_hidden);

    bool sileo_absent = path_absent("/Applications/Sileo.app");
    report("path.sileo_absent", sileo_absent, sileo_absent ? "absent" : "present");
    bool dot_jbroot_absent = path_absent("/.jbroot");
    report("path.dot_jbroot_absent", dot_jbroot_absent, dot_jbroot_absent ? "absent" : "present");

    for (size_t i = 0; i < sizeof(container_dirs) / sizeof(container_dirs[0]); i++) {
        char label[64];
        snprintf(label, sizeof(label), "readdir.%s", i == 0 ? "bundle" : "appgroup");
        bool found = false;
        bool readable = dir_has_jbroot(container_dirs[i], &found);
        if (!readable) {
            report(label, g_expect_hidden, "dir missing");
        } else if (g_expect_hidden) {
            report(label, !found, found ? ".jbroot-* listed" : "no .jbroot-*");
        } else {
            report(label, found, found ? ".jbroot-* listed" : "no .jbroot-*");
        }
    }

    /* (c) environment of an uninjected process. */
    const char *dyld = getenv("DYLD_INSERT_LIBRARIES");
    const char *jbenv = getenv("__MARBLE_JBROOT");
    report("env.dyld_insert", dyld == NULL, dyld ? "present" : "null");
    report("env.marble_jbroot", jbenv == NULL, jbenv ? "present" : "null");

    /* (d) kern.bootargs exposure. */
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
                if (g_expect_hidden)
                    report("sysctl.bootargs", !leak, leak ? "policy-flag-visible" : "clean");
                else
                    report("sysctl.bootargs", true, leak ? "policy-flag-visible" : "clean");
                free(buf);
            }
        }
    }

    /* (e) mount sources must not expose .jbroot paths. */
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

    /* (f) fork/waitpid (forkfix exercise). */
    probe_fork_waitpid();

    /* (g) tweak log marker. */
    probe_tweak_marker();

    char summary[128];
    snprintf(summary, sizeof(summary), "PROBE_SUMMARY pass=%d fail=%d mode=%s",
             g_pass, g_fail, g_expect_hidden ? "hidden" : "visible");
    emit_line(summary);
    return g_fail == 0 ? 0 : 1;
}
