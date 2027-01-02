// SPDX-License-Identifier: BSD-2-Clause-Patent
// Interactive/command launcher for UniXNU-marble's key-only root SSH service.
// Discovers a single XOR-validated RootHide .jbroot-<16HEX> container, exposes
// its UNIX userland on PATH for both interactive and non-interactive sessions,
// and hops interactive logins into zsh/bash with dash as fallback.
#include <dirent.h>
#include <errno.h>
#include <limits.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#ifndef MARBLE_JBROOT_PARENT
#define MARBLE_JBROOT_PARENT "/private/var/containers/Bundle/Application"
#endif

#ifndef MARBLE_FALLBACK_SHELL
#define MARBLE_FALLBACK_SHELL "/usr/libexec/marble-ssh-dash"
#endif

#ifndef MARBLE_EXPECT_JBROOT_UID
#define MARBLE_EXPECT_JBROOT_UID 0
#endif

static const char kBasePath[] = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin";

static int hex_nibble(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'A' && c <= 'F') return 10 + (c - 'A');
    return -1;
}

static int valid_jbroot_name(const char *name) {
    static const char prefix[] = ".jbroot-";
    if (!name || strlen(name) != 24u || strncmp(name, prefix, 8u) != 0) return 0;
    uint64_t val = 0;
    for (size_t i = 0; i < 16u; ++i) {
        int n = hex_nibble(name[8u + i]);
        if (n < 0) return 0;
        val = (val << 4) | (uint64_t)n;
    }
    if (val == 0) return 0;
    uint8_t csum = 0;
    for (unsigned shift = 8u; shift < 64u; shift += 8u) {
        csum ^= (uint8_t)((val >> shift) & 0xffu);
    }
    return csum == (uint8_t)(val & 0xffu);
}

static int find_single_jbroot(const char *parent, char *out, size_t cap) {
    DIR *dir = opendir(parent);
    if (!dir) return 0;
    int found = 0;
    char candidate[PATH_MAX];
    struct dirent *ent;
    while ((ent = readdir(dir)) != NULL) {
        if (!valid_jbroot_name(ent->d_name)) continue;
        int n = snprintf(candidate, sizeof(candidate), "%s/%s", parent, ent->d_name);
        if (n <= 0 || (size_t)n >= sizeof(candidate)) continue;
        struct stat st;
        if (lstat(candidate, &st) != 0) continue;
        if (!S_ISDIR(st.st_mode)) continue;
#if MARBLE_EXPECT_JBROOT_UID >= 0
        if (st.st_uid != (uid_t)MARBLE_EXPECT_JBROOT_UID) continue;
#endif
        if (found > 0) {
            closedir(dir);
            out[0] = '\0';
            return 0;
        }
        if ((size_t)n + 1u > cap) {
            closedir(dir);
            return 0;
        }
        memcpy(out, candidate, (size_t)n + 1u);
        found = 1;
    }
    closedir(dir);
    return found;
}

static void set_default_env(const char *name, const char *value) {
    const char *cur = getenv(name);
    if (!cur || !cur[0]) (void)setenv(name, value, 1);
}

static int is_interactive_login(int argc, char **argv) {
    return argc == 1 && argv[0] && argv[0][0] == '-';
}

int main(int argc, char **argv) {
    char jbroot[PATH_MAX];
    jbroot[0] = '\0';
    int has_jbroot = find_single_jbroot(MARBLE_JBROOT_PARENT, jbroot, sizeof(jbroot));

    char path_buf[PATH_MAX * 4];
    if (has_jbroot) {
        int n = snprintf(path_buf, sizeof(path_buf),
                         "%s/usr/bin:%s/usr/sbin:%s/bin:%s/sbin:%s",
                         jbroot, jbroot, jbroot, jbroot, kBasePath);
        if (n > 0 && (size_t)n < sizeof(path_buf)) {
            (void)setenv("PATH", path_buf, 1);
        } else {
            has_jbroot = 0;
        }
    }
    if (!has_jbroot) {
        (void)setenv("PATH", kBasePath, 1);
    }

    set_default_env("HOME", "/var/root");
    set_default_env("TERM", "xterm-256color");
    set_default_env("LANG", "en_US.UTF-8");

    if (is_interactive_login(argc, argv) && has_jbroot) {
        static const char *const shells[] = {"/bin/zsh", "/bin/bash"};
        static const char *const names[] = {"-zsh", "-bash"};
        for (size_t i = 0; i < sizeof(shells) / sizeof(shells[0]); ++i) {
            char shell_path[PATH_MAX];
            int n = snprintf(shell_path, sizeof(shell_path), "%s%s", jbroot, shells[i]);
            if (n <= 0 || (size_t)n >= sizeof(shell_path)) continue;
            if (access(shell_path, X_OK) != 0) continue;
            (void)setenv("SHELL", shell_path, 1);
            char *const next_argv[] = {(char *)names[i], NULL};
            execv(shell_path, next_argv);
        }
    }

    if (is_interactive_login(argc, argv)) {
        (void)setenv("SHELL", MARBLE_FALLBACK_SHELL, 1);
        char *const next_argv[] = {(char *)"-marble-ssh-dash", NULL};
        execv(MARBLE_FALLBACK_SHELL, next_argv);
    } else {
        char **next_argv = calloc((size_t)argc + 1u, sizeof(char *));
        if (next_argv) {
            next_argv[0] = (char *)"marble-ssh-dash";
            for (int i = 1; i < argc; ++i) next_argv[i] = argv[i];
            next_argv[argc] = NULL;
            execv(MARBLE_FALLBACK_SHELL, next_argv);
            free(next_argv);
        }
    }
    perror("marble-ssh-shell: exec failed");
    return 127;
}
