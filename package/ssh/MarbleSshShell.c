// SPDX-License-Identifier: BSD-2-Clause-Patent
/* Root SSH shell launcher for UniXNU-marble.
 *
 * Dropbear execs this binary as the root shell. It resolves the active
 * Procursus/RootHide jbroot at runtime, exports a full UNIX PATH, and execs
 * the best available interactive shell (zsh, bash, or the bundled dash
 * fallback). It also keeps `ssh host cmd` and the SFTP subsystem working
 * without relying on the read-only System volume for tools or profiles. */
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#define MARBLE_APPS_DIR       "/private/var/containers/Bundle/Application"
#define MARBLE_ROOTLESS_JBROOT "/var/jb"
#define MARBLE_PROFILE_DIR    "/usr/libexec/marble-ssh"
#define MARBLE_FALLBACK_SHELL "/usr/libexec/marble-ssh-dash"
#define MARBLE_APPS_TRUST     "/usr/lib/UniXNUAppSync.dylib"
#define MARBLE_SFTP_SERVER    "/usr/libexec/sftp-server"
#define MARBLE_DEFAULT_PATH   "/usr/bin:/bin:/usr/sbin:/sbin"

static bool marble_hex_upper(char c)
{
    return (c >= '0' && c <= '9') || (c >= 'A' && c <= 'F');
}

static unsigned marble_hex_value(char c)
{
    if (c >= '0' && c <= '9') return (unsigned)(c - '0');
    return (unsigned)(c - 'A' + 10);
}

/* Same randomized jbroot contract as the kernel RootHide policy:
 * .jbroot-<16 uppercase hex>, non-zero, low byte == XOR of bytes 1..7. */
bool marble_ssh_valid_jbroot_name(const char *name)
{
    if (!name || strncmp(name, ".jbroot-", 8) != 0 || strlen(name) != 24)
        return false;
    unsigned char bytes[8];
    for (unsigned i = 0; i < 8; ++i) {
        char hi = name[8 + i * 2];
        char lo = name[9 + i * 2];
        if (!marble_hex_upper(hi) || !marble_hex_upper(lo))
            return false;
        bytes[i] = (unsigned char)((marble_hex_value(hi) << 4) | marble_hex_value(lo));
    }
    bool nonzero = false;
    for (unsigned i = 0; i < 8; ++i)
        nonzero |= bytes[i] != 0;
    if (!nonzero)
        return false;
    unsigned char csum = 0;
    for (unsigned i = 0; i < 7; ++i)
        csum ^= bytes[i];
    return bytes[7] == csum;
}

/* Return 0 and write the unique jbroot path, -1 when none, -2 when ambiguous. */
int marble_ssh_find_jbroot(const char *apps_dir, char *out, size_t cap)
{
    DIR *dir = opendir(apps_dir);
    if (!dir)
        return -1;
    char found[1024];
    int count = 0;
    struct dirent *entry;
    while ((entry = readdir(dir)) != NULL) {
        if (!marble_ssh_valid_jbroot_name(entry->d_name))
            continue;
        char path[1200];
        int n = snprintf(path, sizeof(path), "%s/%s", apps_dir, entry->d_name);
        if (n <= 0 || (size_t)n >= sizeof(path))
            continue;
        struct stat st;
        if (lstat(path, &st) != 0 || !S_ISDIR(st.st_mode) || S_ISLNK(st.st_mode))
            continue;
#ifndef MARBLE_SSH_SHELL_HOST_TEST
        if (st.st_uid != 0)
            continue;
#endif
        ++count;
        if (count == 1)
            snprintf(found, sizeof(found), "%s", path);
    }
    closedir(dir);
    if (count != 1)
        return count == 0 ? -1 : -2;
    if (strlen(found) + 1 > cap)
        return -2;
    memcpy(out, found, strlen(found) + 1);
    return 0;
}

void marble_ssh_build_path(const char *jbroot, char *out, size_t cap)
{
    if (jbroot && jbroot[0]) {
        snprintf(out, cap, "%s/usr/bin:%s/usr/sbin:%s/bin:%s/sbin:%s",
                 jbroot, jbroot, jbroot, jbroot, MARBLE_DEFAULT_PATH);
    } else {
        snprintf(out, cap, "%s", MARBLE_DEFAULT_PATH);
    }
}

#ifndef MARBLE_SSH_SHELL_HOST_TEST
static bool marble_jbroot_exec_allowed(void)
{
    /* Ad-hoc binaries inside jbroot are rejected by AMFI (CT policy 0)
     * whenever the AppSync overlay (appsync=1) is disabled. Keep PATH and
     * the login shell on trusted system/fallback tools in that mode. */
    return access(MARBLE_APPS_TRUST, F_OK) == 0;
}

static int marble_resolve_jbroot(char *out, size_t cap)
{
    if (!marble_jbroot_exec_allowed())
        return -1;
    struct stat st;
    if (lstat(MARBLE_ROOTLESS_JBROOT, &st) == 0 &&
        S_ISDIR(st.st_mode) && !S_ISLNK(st.st_mode)) {
        if (strlen(MARBLE_ROOTLESS_JBROOT) + 1 > cap)
            return -2;
        memcpy(out, MARBLE_ROOTLESS_JBROOT, sizeof(MARBLE_ROOTLESS_JBROOT));
        return 0;
    }
    return marble_ssh_find_jbroot(MARBLE_APPS_DIR, out, cap);
}

static bool marble_is_executable(const char *path)
{
    return access(path, X_OK) == 0;
}

static const char *marble_basename(const char *path)
{
    const char *slash = strrchr(path, '/');
    return slash ? slash + 1 : path;
}

static bool marble_choose_shell(const char *jbroot, char *out, size_t cap)
{
    const char *candidates[8];
    int count = 0;
    char paths[8][1024];
    if (jbroot && jbroot[0]) {
        static const char *const rels[] = {
            "/bin/zsh", "/usr/bin/zsh",
            "/bin/bash", "/usr/bin/bash",
            "/bin/sh", "/usr/bin/dash", "/bin/dash",
        };
        for (size_t i = 0; i < sizeof(rels) / sizeof(rels[0]); ++i) {
            int n = snprintf(paths[count], sizeof(paths[count]), "%s%s", jbroot, rels[i]);
            if (n > 0 && (size_t)n < sizeof(paths[count])) {
                candidates[count] = paths[count];
                ++count;
            }
        }
    }
    candidates[count++] = MARBLE_FALLBACK_SHELL;
    for (int i = 0; i < count; ++i) {
        if (marble_is_executable(candidates[i])) {
            size_t len = strlen(candidates[i]);
            if (len + 1 > cap)
                continue;
            memcpy(out, candidates[i], len + 1);
            return true;
        }
    }
    return false;
}

static void marble_set_default_env(const char *key, const char *value)
{
    const char *current = getenv(key);
    if (!current || !current[0])
        setenv(key, value, 1);
}

static void marble_prepare_environment(const char *jbroot, const char *shell)
{
    char path[4096];
    marble_ssh_build_path(jbroot, path, sizeof(path));
    setenv("PATH", path, 1);
    setenv("SHELL", shell, 1);
    marble_set_default_env("USER", "root");
    marble_set_default_env("LOGNAME", "root");
    marble_set_default_env("HOME", "/var/root");
    marble_set_default_env("TERM", "xterm-256color");
    marble_set_default_env("LANG", "en_US.UTF-8");
    const char *base = marble_basename(shell);
    if (strcmp(base, "zsh") == 0)
        setenv("ZDOTDIR", MARBLE_PROFILE_DIR, 1);
    else if (strcmp(base, "sh") == 0 || strcmp(base, "dash") == 0)
        setenv("ENV", MARBLE_PROFILE_DIR "/profile", 1);
}
#endif

#ifndef MARBLE_SSH_SHELL_HOST_TEST
int main(int argc, char **argv)
{
    char jbroot[1024];
    if (marble_resolve_jbroot(jbroot, sizeof(jbroot)) != 0)
        jbroot[0] = '\0';

    char shell[1024];
    if (!marble_choose_shell(jbroot, shell, sizeof(shell))) {
        fprintf(stderr, "marble-ssh-shell: no usable shell found\n");
        return 127;
    }
    marble_prepare_environment(jbroot, shell);

    bool command = argc >= 3 && strcmp(argv[1], "-c") == 0;
    if (command && strcmp(argv[2], MARBLE_SFTP_SERVER) == 0 &&
        marble_is_executable(MARBLE_SFTP_SERVER)) {
        char *sftp_args[] = { (char *)"sftp-server", NULL };
        execv(MARBLE_SFTP_SERVER, sftp_args);
        /* Fall through to the shell if the direct exec failed. */
    }

    const char *base = marble_basename(shell);
    if (command) {
        /* Run non-interactive commands on the standalone dash fallback while
         * keeping jbroot on PATH, so automation never stalls on optional
         * jbroot shell libraries (interactive sessions still launch zsh/bash). */
        const char *cmd_shell = marble_is_executable(MARBLE_FALLBACK_SHELL)
            ? MARBLE_FALLBACK_SHELL : shell;
        setenv("SHELL", cmd_shell, 1);
        char *args[] = { (char *)cmd_shell, (char *)"-c", argv[2], NULL };
        execv(cmd_shell, args);
        if (cmd_shell != shell && strcmp(cmd_shell, shell) != 0) {
            setenv("SHELL", shell, 1);
            char *fb[] = { (char *)shell, (char *)"-c", argv[2], NULL };
            execv(shell, fb);
        }
    } else if (strcmp(base, "bash") == 0 && isatty(STDIN_FILENO) &&
               access(MARBLE_PROFILE_DIR "/bashrc", R_OK) == 0) {
        char *args[] = { (char *)"bash", (char *)"--noprofile",
                         (char *)"--rcfile", (char *)MARBLE_PROFILE_DIR "/bashrc",
                         (char *)"-i", NULL };
        execv(shell, args);
    } else {
        size_t len = strlen(base) + 2;
        char *login_name = malloc(len);
        if (login_name) {
            snprintf(login_name, len, "-%s", base);
            char *args[] = { login_name, NULL };
            execv(shell, args);
            free(login_name);
        }
        char *args[] = { (char *)shell, NULL };
        execv(shell, args);
    }

    fprintf(stderr, "marble-ssh-shell: exec %s failed: %s\n", shell, strerror(errno));
    if (strcmp(shell, MARBLE_FALLBACK_SHELL) != 0 &&
        marble_is_executable(MARBLE_FALLBACK_SHELL)) {
        setenv("SHELL", MARBLE_FALLBACK_SHELL, 1);
        char *fb[] = { (char *)"-dash", NULL };
        execv(MARBLE_FALLBACK_SHELL, fb);
    }
    return 127;
}
#endif
