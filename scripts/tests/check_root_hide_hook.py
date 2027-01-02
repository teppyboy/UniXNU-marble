#!/usr/bin/env python3
"""Host ASan/UBSan tests for package/roothide/marble_roothide_hook.c gating."""
import os
import subprocess
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ROOT = REPO / 'package/roothide'
SOURCE = ROOT / 'marble_roothide_hook.c'
VALID_JBROOT = '/private/var/containers/Bundle/Application/.jbroot-2B41EA74649BD4DF'

HARNESS = r'''
#define MARBLE_ROOTHIDE_HOOK_TEST
#include "marble_roothide_hook.c"
#include <assert.h>

#define VALID_JBROOT "/private/var/containers/Bundle/Application/.jbroot-2B41EA74649BD4DF"

static const char *g_disable;
static const char *g_jbroot;
static const char *g_log;
static const char *g_prog = "SpringBoard";
static int g_stat_rc = 0;
static mode_t g_stat_mode = S_IFREG | 0600;
static uid_t g_stat_uid = 0;
static char g_stat_path[PATH_MAX];
static int g_dlopen_calls;
static char g_dlopen_path[PATH_MAX];
static int g_dlopen_mode;

static const char *fake_getenv(const char *name)
{
    if (strcmp(name, "DISABLE_TWEAKS") == 0) return g_disable;
    if (strcmp(name, "__MARBLE_JBROOT") == 0) return g_jbroot;
    if (strcmp(name, "MARBLE_ROOTHIDE_HOOK_LOG") == 0) return g_log;
    return NULL;
}

static int fake_stat(const char *path, struct stat *st)
{
    if (g_stat_rc != 0 || strcmp(path, g_stat_path) != 0) {
        errno = ENOENT;
        return -1;
    }
    memset(st, 0, sizeof(*st));
    st->st_mode = g_stat_mode;
    st->st_uid = g_stat_uid;
    return 0;
}

static void *fake_dlopen(const char *path, int mode)
{
    g_dlopen_calls++;
    snprintf(g_dlopen_path, sizeof(g_dlopen_path), "%s", path);
    g_dlopen_mode = mode;
    return (void *)0x1;
}

static const char *fake_progname(void) { return g_prog; }

static void reset_state(void)
{
    g_disable = NULL;
    g_jbroot = VALID_JBROOT;
    g_log = NULL;
    g_prog = "SpringBoard";
    g_stat_rc = 0;
    g_stat_mode = S_IFREG | 0600;
    g_stat_uid = 0;
    snprintf(g_stat_path, sizeof(g_stat_path), "%s/.marble-roothide", VALID_JBROOT);
    g_dlopen_calls = 0;
    g_dlopen_path[0] = '\0';
    g_dlopen_mode = 0;
}

static void install_ops(void)
{
    marble_hook_ops ops = {
        fake_getenv, fake_stat, fake_dlopen, fake_progname,
    };
    marble_roothide_hook_set_ops(&ops);
}

#define CHECK(cond) do { if (!(cond)) { \
    fprintf(stderr, "FAIL line %d: %s\n", __LINE__, #cond); return 1; } } while (0)

int main(int argc, char **argv)
{
    install_ops();

    /* Valid jbroot + root-owned 0600 regular marker -> dlopen TweakInject. */
    reset_state();
    CHECK(marble_roothide_hook_run() == 1);
    CHECK(g_dlopen_calls == 1);
    CHECK(strcmp(g_dlopen_path, VALID_JBROOT "/usr/lib/TweakInject.dylib") == 0);
    CHECK(g_dlopen_mode == (RTLD_NOW | RTLD_GLOBAL));

    /* Missing marker. */
    reset_state();
    g_stat_rc = -1;
    CHECK(marble_roothide_hook_run() == 0 && g_dlopen_calls == 0);

    /* World-writable, group-writable, non-root, non-regular markers. */
    reset_state();
    g_stat_mode = S_IFREG | 0666;
    CHECK(marble_roothide_hook_run() == 0 && g_dlopen_calls == 0);
    reset_state();
    g_stat_mode = S_IFREG | 0620;
    CHECK(marble_roothide_hook_run() == 0 && g_dlopen_calls == 0);
    reset_state();
    g_stat_uid = 501;
    CHECK(marble_roothide_hook_run() == 0 && g_dlopen_calls == 0);
    reset_state();
    g_stat_mode = S_IFDIR | 0700;
    CHECK(marble_roothide_hook_run() == 0 && g_dlopen_calls == 0);

    /* Invalid jbroot: checksum, lowercase, zero, traversal, missing. */
    reset_state();
    g_jbroot = "/private/var/containers/Bundle/Application/.jbroot-2B41EA74649BD4DE";
    CHECK(marble_roothide_hook_run() == 0 && g_dlopen_calls == 0);
    reset_state();
    g_jbroot = "/private/var/containers/Bundle/Application/.jbroot-2b41ea74649bd4df";
    CHECK(marble_roothide_hook_run() == 0 && g_dlopen_calls == 0);
    reset_state();
    g_jbroot = "/private/var/containers/Bundle/Application/.jbroot-0000000000000000";
    CHECK(marble_roothide_hook_run() == 0 && g_dlopen_calls == 0);
    reset_state();
    g_jbroot = "/private/var/containers/Bundle/Application/../.jbroot-2B41EA74649BD4DF";
    CHECK(marble_roothide_hook_run() == 0 && g_dlopen_calls == 0);
    reset_state();
    g_jbroot = NULL;
    CHECK(marble_roothide_hook_run() == 0 && g_dlopen_calls == 0);

    /* DISABLE_TWEAKS=1. */
    reset_state();
    g_disable = "1";
    CHECK(marble_roothide_hook_run() == 0 && g_dlopen_calls == 0);

    /* Hard-deny list. */
    static const char *const denied[] = {
        "launchd", "irisind", "AudioConverterService", "sshd", "marble-jbroot-setup",
    };
    for (size_t i = 0; i < sizeof(denied) / sizeof(denied[0]); ++i) {
        reset_state();
        g_prog = denied[i];
        CHECK(marble_roothide_hook_run() == 0 && g_dlopen_calls == 0);
    }

    /* Optional diagnostic log. */
    reset_state();
    g_log = (argc > 1) ? argv[1] : NULL;
    CHECK(marble_roothide_hook_run() == 1);
    return 0;
}
'''


def main():
    with tempfile.TemporaryDirectory(prefix='roothide-hook-test-') as td:
        tmp = Path(td)
        harness = tmp / 'harness.c'
        harness.write_text(HARNESS)
        binary = tmp / 'hook-test'
        subprocess.run([
            'clang', '-std=c11', '-O1', '-g', '-Wall', '-Wextra', '-Werror',
            '-fsanitize=address,undefined', '-I', str(ROOT),
            str(harness), '-o', str(binary),
        ], check=True)
        log = tmp / 'hook.log'
        env = dict(os.environ)
        for key in ('DISABLE_TWEAKS', '__MARBLE_JBROOT', 'MARBLE_ROOTHIDE_HOOK_LOG'):
            env.pop(key, None)
        r = subprocess.run([str(binary), str(log)], capture_output=True, text=True, env=env)
        assert r.returncode == 0, r.stdout + r.stderr
        data = log.read_text()
        assert 'prog=SpringBoard' in data and 'dlopen=1' in data, data
    print('PASS: RootHide hook gating and TweakInject dlopen path')


if __name__ == '__main__':
    main()
