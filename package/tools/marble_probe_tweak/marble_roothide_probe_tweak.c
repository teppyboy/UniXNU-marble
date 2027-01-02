// SPDX-License-Identifier: BSD-2-Clause-Patent
/* Minimal RootHide/ElleKit probe tweak.
 *
 * Constructor appends machine-readable lines to:
 *   $MARBLE_TWEAK_LOG if non-empty, else
 *   $TMPDIR/marble-roothide-tweak.log if TMPDIR set, else
 *   /tmp/marble-roothide-tweak.log
 * Logging silently no-ops if the file cannot be opened; never crashes the host.
 */
#define _DARWIN_C_SOURCE 1

#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <mach-o/dyld.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define MAX_IMAGES 64

static void tweak_write_all(int fd, const char *buf, size_t len)
{
    size_t done = 0;
    while (done < len) {
        ssize_t n = write(fd, buf + done, len - done);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            break;
        }
        if (n == 0)
            break;
        done += (size_t)n;
    }
}

static void tweak_log_line(int fd, const char *fmt, ...)
    __attribute__((format(printf, 2, 3)));

#include <stdarg.h>

static void tweak_log_line(int fd, const char *fmt, ...)
{
    char line[1024];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(line, sizeof(line), fmt, ap);
    va_end(ap);
    if (n <= 0)
        return;
    size_t len = (size_t)n < sizeof(line) ? (size_t)n : sizeof(line) - 1;
    tweak_write_all(fd, line, len);
}

static void tweak_resolve_log_path(char *out, size_t outsz)
{
    const char *env = getenv("MARBLE_TWEAK_LOG");
    if (env && env[0]) {
        snprintf(out, outsz, "%s", env);
        return;
    }
    const char *tmp = getenv("TMPDIR");
    if (tmp && tmp[0]) {
        snprintf(out, outsz, "%s/marble-roothide-tweak.log", tmp);
        return;
    }
    snprintf(out, outsz, "/tmp/marble-roothide-tweak.log");
}

static void tweak_log_jbroot(int fd)
{
    typedef const char *(*jbroot_fn)(const char *);
    void *sym = dlsym(RTLD_DEFAULT, "jbroot");
    if (!sym) {
        tweak_log_line(fd, "TWEAK jbroot=unavailable\n");
        return;
    }
    jbroot_fn fn = NULL;
    memcpy(&fn, &sym, sizeof(fn) < sizeof(sym) ? sizeof(fn) : sizeof(sym));
    if (!fn) {
        tweak_log_line(fd, "TWEAK jbroot=unavailable\n");
        return;
    }
    const char *resolved = fn("/usr/lib");
    if (!resolved) {
        tweak_log_line(fd, "TWEAK jbroot=unavailable\n");
        return;
    }
    tweak_log_line(fd, "TWEAK jbroot=%s\n", resolved);
}

__attribute__((constructor))
static void marble_roothide_probe_tweak_init(void)
{
    char path[512];
    tweak_resolve_log_path(path, sizeof(path));
    int fd = open(path, O_WRONLY | O_CREAT | O_APPEND, 0600);
    if (fd < 0)
        return;

    const char *prog = getprogname();
    if (!prog)
        prog = "?";
    uint32_t total = _dyld_image_count();
    uint32_t capped = total < MAX_IMAGES ? total : MAX_IMAGES;
    tweak_log_line(fd,
                   "TWEAK pid=%d prog=%s images=%u marker=1\n",
                   (int)getpid(), prog, (unsigned)capped);
    for (uint32_t i = 0; i < capped; i++) {
        const char *name = _dyld_get_image_name(i);
        if (!name)
            name = "?";
        tweak_log_line(fd, "TWEAK image[%u]=%s\n", (unsigned)i, name);
    }
    tweak_log_jbroot(fd);
    tweak_log_line(fd, "TWEAK marker=1\n");
    close(fd);
}
