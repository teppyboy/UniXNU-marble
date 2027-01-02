// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <sys/param.h>
#include <sys/proc.h>
#include <sys/vnode_internal.h>
#include <sys/codesign.h>
#include <sys/fcntl.h>
#include <sys/systm.h>
#include <sys/unistd.h>
#include <sys/kauth.h>
#include <sys/syscall.h>

volatile uint64_t marble_metadata_directory_open_count;
volatile uint64_t marble_metadata_directory_access_count;

static boolean_t marble_is_usr_libexec_dir(const char *path)
{
    static const char prefix[] = "/usr/libexec";
    const size_t plen = sizeof(prefix) - 1;
    if (!path || strncmp(path, prefix, plen) != 0)
        return FALSE;
    const char *p = path + plen;
    while (*p == '/')
        ++p;
    return *p == '\0';
}

static boolean_t marble_is_direct_libexec_executable(const char *executable_path)
{
    static const char prefix[] = "/usr/libexec/";
    const size_t plen = sizeof(prefix) - 1;
    if (!executable_path || strncmp(executable_path, prefix, plen) != 0)
        return FALSE;
    const char *base = executable_path + plen;
    if (base[0] == '\0' || !strcmp(base, ".") || !strcmp(base, ".."))
        return FALSE;
    return strchr(base, '/') == NULL;
}

static boolean_t marble_own_executable_directory(proc_t process, const char *path)
{
    if (!process || !marble_is_usr_libexec_dir(path) ||
        !csproc_get_platform_binary(process))
        return FALSE;
    vnode_t executable = proc_getexecutablevnode(process);
    if (!executable)
        return FALSE;
    if (!vnode_isreg(executable)) {
        vnode_put(executable);
        return FALSE;
    }
    char executable_path[MAXPATHLEN];
    int length = sizeof(executable_path);
    int error = vn_getpath(executable, executable_path, &length);
    vnode_put(executable);
    return !error && marble_is_direct_libexec_executable(executable_path);
}

/* CoreFoundation resolves standalone /usr/libexec daemons through a directory
 * descriptor (and access(R_OK) / access(R_OK|X_OK)) on /usr/libexec itself.
 * Only when an ordinary read-only open of /usr/libexec is denied with EPERM or
 * EACCES do we retry verified direct /usr/libexec/* platform binaries with
 * search-only capability (O_EXEC | O_DIRECTORY), keeping FREAD/FWRITE clear.
 * Callers authorized for read-only open keep FREAD intact on the first attempt.
 * Existing vnode and sandbox checks authorize both attempts; directory
 * enumeration keeps its ordinary descriptor read-mode requirement.
 */
int native_marble_metadata_directory_open(proc_t process, user_addr_t user_path, int flags)
{
    if ((flags & (O_ACCMODE | O_CREAT | O_TRUNC | O_APPEND | O_EVTONLY | O_EXEC | O_SYMLINK)) != 0)
        return flags;
    char path[MAXPATHLEN];
    size_t copied;
    if (copyinstr(user_path, path, sizeof(path), &copied) ||
        !marble_own_executable_directory(process, path))
        return flags;
    __atomic_fetch_add(&marble_metadata_directory_open_count, 1, __ATOMIC_RELAXED);
    return flags | O_EXEC | O_DIRECTORY;
}

int native_marble_metadata_directory_access(proc_t process, vnode_t directory, int mode)
{
    if ((mode & (R_OK | W_OK | _ACCESS_EXTENDED_MASK)) != R_OK ||
        !directory || !vnode_isdir(directory))
        return mode;
    char path[MAXPATHLEN];
    int length = sizeof(path);
    if (vn_getpath(directory, path, &length) ||
        !marble_own_executable_directory(process, path))
        return mode;
    __atomic_fetch_add(&marble_metadata_directory_access_count, 1, __ATOMIC_RELAXED);
    return (mode & ~R_OK) | X_OK;
}

/* PRUpdater authenticates the host in the opposite direction to PosterBoard's
 * client lookup. Match both signed identity and installed executable, and
 * leave verification of com.apple.runningboard.posterkit.host to PosterKit. */
static boolean_t marble_poster_executable(proc_t process, const char *expected)
{
    vnode_t executable = proc_getexecutablevnode(process);
    if (!executable) return FALSE;
    char path[MAXPATHLEN];
    int length = sizeof(path);
    int error = vn_getpath(executable, path, &length);
    vnode_put(executable);
    return !error && !strcmp(path, expected);
}

static boolean_t marble_poster_provider(proc_t process)
{
    static const struct { const char *identifier; const char *executable; } providers[] = {
#include "MarblePosterProviders.inc"
    };
    const char *identity = csproc_get_identity(process);
    if (!identity) return FALSE;
    for (unsigned i = 0; i < sizeof(providers) / sizeof(providers[0]); ++i)
        if (!strcmp(identity, providers[i].identifier) &&
            marble_poster_executable(process, providers[i].executable)) return TRUE;
    return FALSE;
}

volatile uint64_t marble_poster_signature_queries;
int native_marble_poster_signature_query(proc_t actor, proc_t target, unsigned operation)
{
    if (!actor || !target ||
        (operation != CS_OPS_STATUS && operation != CS_OPS_CDHASH &&
         operation != CS_OPS_CDHASH_WITH_INFO && operation != CS_OPS_PIDOFFSET &&
         operation != CS_OPS_IDENTITY && operation != CS_OPS_BLOB &&
         operation != CS_OPS_TEAMID && operation != CS_OPS_VALIDATION_CATEGORY &&
         operation != CS_OPS_ENTITLEMENTS_BLOB &&
         operation != CS_OPS_DER_ENTITLEMENTS_BLOB) ||
        !csproc_get_platform_binary(actor) || !csproc_get_platform_binary(target)) return 0;
    boolean_t from_host = !strcmp(proc_best_name(actor), "PosterBoard");
    proc_t host = from_host ? actor : target;
    const char *host_id = csproc_get_identity(host);
    if (!host_id || strcmp(host_id, "com.apple.PosterBoard") ||
        !marble_poster_executable(host, "/Applications/PosterBoard.app/PosterBoard")) return 0;
    if (!from_host && !marble_poster_provider(actor)) return 0;
    kauth_cred_t actor_cred = kauth_cred_proc_ref(actor);
    kauth_cred_t target_cred = kauth_cred_proc_ref(target);
    int same_user = kauth_cred_getuid(actor_cred) == kauth_cred_getuid(target_cred);
    kauth_cred_unref(&actor_cred);
    kauth_cred_unref(&target_cred);
    if (!same_user) return 0;
    __atomic_fetch_add(&marble_poster_signature_queries, 1, __ATOMIC_RELAXED);
    return 1;
}

/* maild queries its own read-only code-signature state during startup; its
 * sandbox profile denies the self query. Allow only the signed maild daemon
 * querying itself for read-only csops; all other callers stay with Sandbox. */
volatile uint64_t marble_maild_self_signature_queries;
int native_marble_maild_self_signature_query(proc_t actor, proc_t target, unsigned operation)
{
    if (!actor || actor != target ||
        (operation != CS_OPS_STATUS && operation != CS_OPS_CDHASH &&
         operation != CS_OPS_CDHASH_WITH_INFO && operation != CS_OPS_PIDOFFSET &&
         operation != CS_OPS_IDENTITY && operation != CS_OPS_BLOB &&
         operation != CS_OPS_TEAMID && operation != CS_OPS_VALIDATION_CATEGORY &&
         operation != CS_OPS_ENTITLEMENTS_BLOB &&
         operation != CS_OPS_DER_ENTITLEMENTS_BLOB) ||
        !csproc_get_platform_binary(actor)) return 0;
    const char *identity = csproc_get_identity(actor);
    if (!identity || strcmp(identity, "com.apple.email.maild")) return 0;
    __atomic_fetch_add(&marble_maild_self_signature_queries, 1, __ATOMIC_RELAXED);
    return 1;
}

/* cloudd updates timestamps on its own CloudKit cache files with setattrlist;
 * its Autobox profile omits syscall-unix 221 although the path-based vnode
 * checks still authorize the operation. Grant only the signed cloudd daemon
 * this one syscall; every other syscall and all vnode checks remain enforced. */
volatile uint64_t marble_cloudd_setattrlist_calls;
int native_marble_cloudd_setattrlist(proc_t process, int scnum)
{
    if (!process || scnum != SYS_setattrlist || !csproc_get_platform_binary(process)) return 0;
    const char *identity = csproc_get_identity(process);
    if (!identity || strcmp(identity, "com.apple.cloudd")) return 0;
    __atomic_fetch_add(&marble_cloudd_setattrlist_calls, 1, __ATOMIC_RELAXED);
    return 1;
}

/* PosterBoard and its registered poster extensions query APFS directory stats
 * and label snapshot-cache files purgeable. Their stock sandbox profiles omit
 * these two APFS fsctls; allow only those exact base commands for the signed
 * PosterBoard host and its registered providers. APFS and UNIX permissions
 * still enforce ownership, modes, and the filesystem's own checks. */
static boolean_t marble_poster_host(proc_t process)
{
    const char *identity = csproc_get_identity(process);
    return identity && !strcmp(identity, "com.apple.PosterBoard") &&
        marble_poster_executable(process, "/Applications/PosterBoard.app/PosterBoard");
}

volatile uint64_t marble_poster_fsctl_calls;
int native_marble_poster_fsctl(proc_t process, u_long cmd)
{
    const u_long base = cmd & 0xffff;
    if (!process || (base != 0x4a6f && base != 0x4a71) ||
        !csproc_get_platform_binary(process)) return 0;
    if (!marble_poster_host(process) && !marble_poster_provider(process)) return 0;
    __atomic_fetch_add(&marble_poster_fsctl_calls, 1, __ATOMIC_RELAXED);
    return 1;
}

/* audiomxd creates its capture scratch directory under /private/var/tmp; its
 * sandbox profile lacks file-write-create for that path. Allow only the signed
 * audiomxd daemon creating the exact AudioCapture entry under /private/var/tmp.
 * Ownership and mode checks still apply. */
volatile uint64_t marble_audiomxd_capture_create_calls;
int native_marble_audiomxd_capture_create(proc_t process, vnode_t dvp, struct componentname *cnp)
{
    if (!process || !dvp || !cnp || !csproc_get_platform_binary(process)) return 0;
    const char *identity = csproc_get_identity(process);
    if (!identity || strcmp(identity, "com.apple.audiomxd")) return 0;
    static const char capture[] = "AudioCapture";
    if (cnp->cn_namelen != sizeof(capture) - 1 ||
        memcmp(cnp->cn_nameptr, capture, sizeof(capture) - 1)) return 0;
    char path[MAXPATHLEN];
    int length = sizeof(path);
    if (vn_getpath(dvp, path, &length)) return 0;
    const char *canonical = !strncmp(path, "/private/var/", 13) ? path + 8 : path;
    if (strcmp(canonical, "/var/tmp")) return 0;
    __atomic_fetch_add(&marble_audiomxd_capture_create_calls, 1, __ATOMIC_RELAXED);
    return 1;
}
