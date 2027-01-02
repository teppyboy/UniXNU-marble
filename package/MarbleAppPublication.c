// SPDX-License-Identifier: BSD-2-Clause-Patent
// LaunchServices rebuild policy adapted from UniXNU-sheng 5ef48217d479bdf3adaf909032bc3d56d410b7de.
#include <sys/param.h>
#include <sys/proc.h>
#include <sys/mount_internal.h>
#include <sys/vnode_internal.h>
#include <sys/sysproto.h>
#include <sys/systm.h>
#include <sys/uio_internal.h>
#include <sys/dirent.h>
#include <sys/fcntl.h>
#include <kern/kalloc.h>
#include <pexpert/pexpert.h>

volatile int marble_ls_store_status = -1;
volatile int marble_ls_store_error;
volatile int marble_ls_sem_error;
volatile int marble_placeholders_pruned;
volatile int marble_placeholders_error;
extern void IOLog(const char *, ...);
void native_marble_ls_store_rebuild(proc_t, user_addr_t);

static int pathExists(const char *path, enum vtype *type_out)
{
    vnode_t vp = NULLVP;
    int error = vnode_lookup(path, VNODE_LOOKUP_NOFOLLOW, &vp, vfs_context_current());
    if (error) return error;
    if (type_out) *type_out = vnode_vtype(vp);
    vnode_put(vp);
    return 0;
}

static int unlinkOrRmdir(proc_t process, user_addr_t scratch, const char *path, int is_dir)
{
    size_t len = strlen(path) + 1;
    if (len > 0x3ff) return ENAMETOOLONG;
    int error = copyout(path, scratch + 0xc00, len);
    if (error) return error;
    int32_t result = 0;
    if (is_dir) {
        struct rmdir_args req = {.path = scratch + 0xc00};
        return rmdir(process, &req, &result);
    }
    struct unlink_args req = {.path = scratch + 0xc00};
    return unlink(process, &req, &result);
}

/* lsd checks this semaphore at startup; when it is absent it runs
 * _LSServerCleanEphemeralMobileContainersForFirstBoot() and deletes the
 * containers our early daemons just created. */
static int createFirstBootSem(proc_t process, user_addr_t scratch)
{
    static const char firstboot_sem[] = "com.apple.lsd.firstboot";
    int sem_err = copyout(firstboot_sem, scratch + 0xc00, sizeof(firstboot_sem));
    if (!sem_err) {
        struct sem_open_args sreq = {
            .name = scratch + 0xc00,
            .oflag = O_CREAT,
            .mode = 0666,
            .value = 0,
        };
        user_addr_t sem_fd = 0;
        sem_err = sem_open(process, &sreq, &sem_fd);
        if (!sem_err) {
            struct sem_close_args creq = {.sem = sem_fd};
            int32_t cres = 0;
            (void)sem_close(process, &creq, &cres);
        }
    }
    return sem_err;
}

static int names(const char *path, const char *prefix, char (*result)[64], unsigned capacity, unsigned *count)
{
    *count = 0;
    vfs_context_t context = vfs_context_current();
    vnode_t directory = NULLVP;
    int error = vnode_lookup(path, VNODE_LOOKUP_NOFOLLOW, &directory, context);
    if (error) return error;
    error = VNOP_OPEN(directory, FREAD, context);
    if (error) { vnode_put(directory); return error; }
    const unsigned size = 8192;
    uint8_t *buffer = kalloc_data_tag(size, Z_WAITOK, VM_KERN_MEMORY_FILE);
    uio_t uio = buffer ? uio_create(1, 0, UIO_SYSSPACE, UIO_READ) : NULL;
    if (!uio) error = ENOMEM;
    int eof = 0;
    size_t prefix_length = strlen(prefix);
    while (!error && !eof && *count < capacity) {
        uio_reset(uio, uio_offset(uio), UIO_SYSSPACE, UIO_READ);
        uio_addiov(uio, CAST_USER_ADDR_T(buffer), size);
        int entries = 0;
        error = vnode_readdir64(directory, uio, VNODE_READDIR_EXTENDED, &eof, &entries, context);
        unsigned used = size - (unsigned)uio_resid(uio);
        if (error || !used) break;
        for (unsigned at = 0; at + offsetof(struct direntry, d_name) < used && *count < capacity;) {
            const struct direntry *entry = (const struct direntry *)(buffer + at);
            if (!entry->d_reclen || at + entry->d_reclen > used) { error = EINVAL; break; }
            int dot = entry->d_name[0] == '.' && (entry->d_namlen == 1 ||
                (entry->d_namlen == 2 && entry->d_name[1] == '.'));
            if (!dot && entry->d_namlen < 64 && !strncmp(entry->d_name, prefix, prefix_length)) {
                memcpy(result[*count], entry->d_name, entry->d_namlen);
                result[(*count)++][entry->d_namlen] = 0;
            }
            at += entry->d_reclen;
        }
    }
    if (uio) uio_free(uio);
    if (buffer) kfree_data(buffer, size);
    VNOP_CLOSE(directory, FREAD, context);
    vnode_put(directory);
    return error;
}

static int removeTree(proc_t process, user_addr_t scratch, const char *target, unsigned depth)
{
    enum vtype kind = VNON;
    int error = pathExists(target, &kind);
    if (error) return error == ENOENT ? 0 : error;
    if (kind != VDIR) return unlinkOrRmdir(process, scratch, target, 0);
    if (depth >= 8) return ELOOP;
    char (*entries)[64] = kalloc_data_tag(64 * 64, Z_WAITOK, VM_KERN_MEMORY_FILE);
    char *child = kalloc_data_tag(512, Z_WAITOK, VM_KERN_MEMORY_FILE);
    if (!entries || !child) {
        error = ENOMEM;
        goto out;
    }
    for (unsigned pass = 0; pass < 32; ++pass) {
        unsigned count = 0;
        error = names(target, "", entries, 64, &count);
        if (error) break;
        if (!count) break;
        for (unsigned i = 0; i < count; ++i) {
            int n = snprintf(child, 512, "%s/%s", target, entries[i]);
            if (n <= 0 || n >= 512) { error = ENAMETOOLONG; break; }
            error = removeTree(process, scratch, child, depth + 1);
            if (error) break;
        }
        if (error || count < 64) break;
    }
    if (!error) error = unlinkOrRmdir(process, scratch, target, 1);
out:
    if (entries) kfree_data(entries, 64 * 64);
    if (child) kfree_data(child, 512);
    return error;
}

static unsigned prunePlaceholderContainers(proc_t process, user_addr_t scratch, int force_rebuild, int *err_out)
{
    static const char prune_marker[] = "/private/var/db/.marble-placeholders-pruned-v1";
    static const char bundle_root[] = "/private/var/containers/Bundle/Application";
    *err_out = 0;
    if (!force_rebuild && pathExists(prune_marker, NULL) == 0) return 0;
    char (*uuids)[64] = kalloc_data_tag(128 * 64, Z_WAITOK, VM_KERN_MEMORY_FILE);
    char (*items)[64] = kalloc_data_tag(16 * 64, Z_WAITOK, VM_KERN_MEMORY_FILE);
    char *probe = kalloc_data_tag(512, Z_WAITOK, VM_KERN_MEMORY_FILE);
    char *container = kalloc_data_tag(256, Z_WAITOK, VM_KERN_MEMORY_FILE);
    unsigned pruned = 0;
    if (!uuids || !items || !probe || !container) {
        *err_out = ENOMEM;
        goto out;
    }
    unsigned ucount = 0;
    int list_err = names(bundle_root, "", uuids, 128, &ucount);
    if (list_err) {
        if (list_err != ENOENT) *err_out = list_err;
        goto out;
    }
    for (unsigned u = 0; u < ucount; ++u) {
        /* Never touch hidden directories such as .jbroot-<HEX>. */
        if (uuids[u][0] == '.') continue;
        snprintf(container, 256, "%s/%s", bundle_root, uuids[u]);
        enum vtype ckind = VNON;
        if (pathExists(container, &ckind) != 0 || ckind != VDIR) continue;
        unsigned icount = 0;
        if (names(container, "", items, 16, &icount) != 0) continue;
        int is_placeholder = 0;
        for (unsigned i = 0; i < icount; ++i) {
            size_t nlen = strlen(items[i]);
            if (nlen <= 4 || strcmp(items[i] + nlen - 4, ".app") != 0) continue;
            snprintf(probe, 512, "%s/%s", container, items[i]);
            enum vtype akind = VNON;
            if (pathExists(probe, &akind) != 0 || akind != VDIR) continue;
            /* Must be a placeholder stub with no executable shadowed by a real
             * bundle published under /Applications. */
            snprintf(probe, 512, "%s/%s/PlaceholderEntitlements.plist", container, items[i]);
            if (pathExists(probe, NULL) != 0) continue;
            char app_stem[64];
            memcpy(app_stem, items[i], nlen - 4);
            app_stem[nlen - 4] = 0;
            snprintf(probe, 512, "%s/%s/%s", container, items[i], app_stem);
            if (pathExists(probe, NULL) != ENOENT) continue;
            snprintf(probe, 512, "/Applications/%s/Info.plist", items[i]);
            if (pathExists(probe, NULL) != 0) continue;
            is_placeholder = 1;
            break;
        }
        if (!is_placeholder) continue;
        int rm_err = removeTree(process, scratch, container, 0);
        if (rm_err) {
            *err_out = rm_err;
            IOLog("MarbleApps: failed to prune placeholder %s err=%d\n", uuids[u], rm_err);
        } else {
            ++pruned;
        }
    }
    if (!*err_out) {
        vnode_t mvp = NULLVP;
        if (vnode_open(prune_marker, O_CREAT | FWRITE | O_TRUNC, 0600, 0, &mvp, vfs_context_current()) == 0 && mvp) {
            (void)vnode_close(mvp, FWRITE, vfs_context_current());
        }
    }
out:
    if (uuids) kfree_data(uuids, 128 * 64);
    if (items) kfree_data(items, 16 * 64);
    if (probe) kfree_data(probe, 512);
    if (container) kfree_data(container, 256);
    IOLog("MarbleApps: placeholders pruned=%u error=%d\n", pruned, *err_out);
    return pruned;
}

void native_marble_ls_store_rebuild(proc_t process, user_addr_t scratch)
{
    /* Ensure the root-only persistent 4K code-signature cache directory exists
     * before launchd maps dyld_shared_cache. */
    {
        static const char cs4k_dir[] = "/private/var/db/cs4k";
        if (!copyout(cs4k_dir, scratch + 0xc00, sizeof(cs4k_dir))) {
            struct mkdir_args md = {.path = scratch + 0xc00, .mode = 0700};
            int32_t md_result = 0;
            (void)mkdir(process, &md, &md_result);
        }
    }
    /* Once LaunchServices has rebuilt once with top-layer Applications bindfs
     * + persistent UUID + cold-cache bindfs_vget (marked by
     * /private/var/db/.marble-ls-bindfs-v4), reuse the database across reboots
     * unless marble-rebuild-ls=1 is passed.
     *
     * On iOS 18, lsd checks sem_open("com.apple.lsd.firstboot", 0) on startup;
     * if absent, it runs _LSServerCleanEphemeralMobileContainersForFirstBoot(),
     * which deletes every container not equal to /, /private/var, /private/preboot,
     * or /private/var/mobile — wiping out our bindfs overlays at /Applications
     * (staged system apps) and /System/Library/CoreServices (SpringBoard.app).
     * Pre-creating the semaphore when reusing .csstore preserves those containers. */
    static const char ls_marker[] = "/private/var/db/.marble-ls-bindfs-v4";
    int force_rebuild = 0;
    (void)PE_parse_boot_argn("marble-rebuild-ls", &force_rebuild, sizeof(force_rebuild));
    int prune_error = 0;
    unsigned pruned = prunePlaceholderContainers(process, scratch, force_rebuild, &prune_error);
    marble_placeholders_pruned = (int)pruned;
    marble_placeholders_error = prune_error;
    if (pruned > 0) force_rebuild = 1;
    if (!force_rebuild) {
        vnode_t mvp = NULLVP;
        if (vnode_lookup(ls_marker, VNODE_LOOKUP_NOFOLLOW, &mvp, vfs_context_current()) == 0) {
            vnode_put(mvp);
            const int sem_err = createFirstBootSem(process, scratch);
            marble_ls_sem_error = sem_err;
            marble_ls_store_status = 0;
            IOLog("MarbleApps: LaunchServices reused (marker present, firstboot sem=%d)\n", sem_err);
            return;
        }
    }
    /* Clean up superseded v1/v2/v3 markers if present. */
    {
        static const char *old_markers[] = {
            "/private/var/db/.marble-ls-bindfs-v1",
            "/private/var/db/.marble-ls-bindfs-v2",
            "/private/var/db/.marble-ls-bindfs-v3"
        };
        for (unsigned i = 0; i < sizeof(old_markers) / sizeof(old_markers[0]); ++i) {
            if (!copyout(old_markers[i], scratch + 0xc00, strlen(old_markers[i]) + 1)) {
                struct unlink_args req = {.path = scratch + 0xc00};
                int32_t res = 0;
                (void)unlink(process, &req, &res);
            }
        }
    }
    /* lsd container UUIDs belong to each Data installation. Discover them;
     * remove the generated database before lsd scans the published apps. */
    static const char *parents[] = {
        "/private/var/mobile/Containers/Data/InternalDaemon",
        "/private/var/containers/Data/InternalDaemon",
        "/private/var/containers/Data/System"
    };
    char (*containers)[64] = kalloc_data_tag(128 * 64, Z_WAITOK, VM_KERN_MEMORY_FILE);
    char (*files)[64] = kalloc_data_tag(8 * 64, Z_WAITOK, VM_KERN_MEMORY_FILE);
    char *path = kalloc_data_tag(256, Z_WAITOK, VM_KERN_MEMORY_FILE);
    unsigned removed = 0, looked = 0;
    if (!containers || !files || !path) {
        marble_ls_store_error = ENOMEM;
        goto done;
    }
    for (unsigned parent = 0; parent < sizeof(parents) / sizeof(parents[0]); ++parent) {
        unsigned count = 0;
        if (names(parents[parent], "", containers, 128, &count)) continue;
        for (unsigned container = 0; container < count; ++container) {
            snprintf(path, 256, "%s/%s/Library/Caches", parents[parent], containers[container]);
            unsigned found = 0;
            if (names(path, "com.apple.LaunchServices-", files, 8, &found)) continue;
            ++looked;
            for (unsigned file = 0; file < found; ++file) {
                snprintf(path, 256, "%s/%s/Library/Caches/%s", parents[parent], containers[container], files[file]);
                int error = copyout(path, scratch + 0xc00, strlen(path) + 1);
                struct unlink_args request = {.path = scratch + 0xc00};
                int32_t result = 0;
                if (!error) error = unlink(process, &request, &result);
                if (!error) ++removed;
                else marble_ls_store_error = error;
            }
        }
    }
    if (!marble_ls_store_error) {
        /* Always create the semaphore on the rebuild path too, so lsd never
         * wipes the containers created during this boot. */
        marble_ls_sem_error = createFirstBootSem(process, scratch);
        /* Only latch the reuse marker once a LaunchServices database actually
         * existed. A fresh Data volume has none (looked == 0, removed == 0);
         * marking it there made every later boot reuse the placeholder state
         * that lsd generated on the first boot. */
        if (looked || removed) {
            vnode_t mvp = NULLVP;
            if (vnode_open(ls_marker, O_CREAT | FWRITE | O_TRUNC, 0600, 0, &mvp, vfs_context_current()) == 0 && mvp) {
                (void)vnode_close(mvp, FWRITE, vfs_context_current());
            }
        }
    }
done:
    marble_ls_store_status = (int)(removed * 1000 + looked);
    IOLog("MarbleApps: LaunchServices databases=%u containers=%u error=%d sem=%d\n",
          removed, looked, marble_ls_store_error, marble_ls_sem_error);
    if (containers) kfree_data(containers, 128 * 64);
    if (files) kfree_data(files, 8 * 64);
    if (path) kfree_data(path, 256);
}
