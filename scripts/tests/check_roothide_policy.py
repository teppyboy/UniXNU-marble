"""Host ASan/UBSan test for package/runtime/MarbleRootHidePolicy27.c."""
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
with tempfile.TemporaryDirectory() as td:
    td = Path(td)
    test_c = td / 'test.c'
    test_c.write_text(r'''
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "MarbleRootHidePolicy27.c"

int main(void) {
    uint64_t brand = 0;
    assert(marble_roothide_valid_name(".jbroot-2B41EA74649BD4DF", &brand));
    assert(brand == 0x2B41EA74649BD4DFULL);
    assert(marble_roothide_valid_name(".jbroot-2B41EA74649BD4DF/usr/lib", NULL));
    assert(!marble_roothide_valid_name(".jbroot-2B41EA74649BD4DE", NULL));
    assert(!marble_roothide_valid_name(".jbroot-2b41ea74649bd4df", NULL));
    assert(!marble_roothide_valid_name(".jbroot-0000000000000000", NULL));
    assert(!marble_roothide_valid_name(".jbroot-2B41EA74649BD4DFx", NULL));

    /* Default-off gate. */
    assert(!native_marble_roothide_enabled());
    marble_roothide_host_set_enabled(1);
    assert(native_marble_roothide_enabled());
    marble_roothide_host_set_enabled(0);
    assert(!native_marble_roothide_enabled());

    /* Process mark: root setup and injected/allowlisted stay visible. */
    assert(!native_marble_roothide_process_marked(FALSE, FALSE));
    assert(native_marble_roothide_process_marked(TRUE, FALSE));
    assert(native_marble_roothide_process_marked(FALSE, TRUE));
    assert(native_marble_roothide_process_marked(TRUE, TRUE));

    assert(native_marble_roothide_hidden_name(".jbroot-2B41EA74649BD4DF", 24, FALSE));
    assert(!native_marble_roothide_hidden_name(".jbroot-2B41EA74649BD4DF", 24, TRUE));
    assert(native_marble_roothide_hidden_name(".jbroot-BAD", 11, FALSE));
    assert(native_marble_roothide_hidden_name("jbroot", 6, FALSE));
    assert(native_marble_roothide_hidden_name(".jbroot", 7, FALSE));
    assert(!native_marble_roothide_hidden_name("Documents", 9, FALSE));
    assert(!native_marble_roothide_hidden_name(NULL, 0, FALSE));

    /* Directory-scoped entry hiding. */
    assert(native_marble_roothide_hidden_entry("/private/var/containers/Bundle/Application",
        ".jbroot-2B41EA74649BD4DF", 24, FALSE));
    assert(native_marble_roothide_hidden_entry("/private/var/db", "marble", 6, FALSE));
    assert(native_marble_roothide_hidden_entry("/private/var/ngpu", "jbroot", 6, FALSE));
    assert(!native_marble_roothide_hidden_entry("/private/var/db", "timezone", 8, FALSE));
    assert(!native_marble_roothide_hidden_entry("/private/var/db", "marble", 6, TRUE));
    assert(!native_marble_roothide_hidden_entry("/private/var/mobile/Library",
        "marble", 6, FALSE));

    assert(native_marble_roothide_hidden_path("/private/var/containers/Bundle/Application/.jbroot-2B41EA74649BD4DF/Applications/irisin.app", FALSE));
    assert(!native_marble_roothide_hidden_path("/private/var/containers/Bundle/Application/.jbroot-2B41EA74649BD4DF/Applications/irisin.app", TRUE));
    assert(native_marble_roothide_hidden_path("/private/var/mobile/Containers/Shared/AppGroup/.jbroot-2B41EA74649BD4DF/var", FALSE));
    assert(native_marble_roothide_hidden_path("/private/var/db/marble/jbrand", FALSE));
    assert(native_marble_roothide_hidden_path("/private/var/ngpu/jbroot/x", FALSE));
    assert(native_marble_roothide_hidden_path("/var/jb/usr/lib", FALSE));
    assert(native_marble_roothide_hidden_path("/private/var/jb/usr/lib", FALSE));
    assert(native_marble_roothide_hidden_path("/tmp/bin/ls", FALSE));
    assert(native_marble_roothide_hidden_path("/tmp/usr/bin/apt", FALSE));
    assert(native_marble_roothide_hidden_path("/private/tmp/bin/ls", FALSE));
    assert(native_marble_roothide_hidden_path("/Applications/Sileo.app", FALSE));
    assert(native_marble_roothide_hidden_path("/.jbroot", FALSE));
    assert(native_marble_roothide_hidden_path("/.jbroot-2B41EA74649BD4DF/x", FALSE));
    assert(native_marble_roothide_hidden_path("/private/var/db/../db/marble", FALSE));
    assert(native_marble_roothide_hidden_path("/var/jb/./usr", FALSE));
    assert(!native_marble_roothide_hidden_path("/private/var/db/timezone", FALSE));
    assert(!native_marble_roothide_hidden_path("/private/var/containers/Bundle/Application/1234/App.app", FALSE));
    assert(!native_marble_roothide_hidden_path("/private/var/db/marble", TRUE));
    assert(native_marble_roothide_hidden_proc_path("/var/jb/usr/libexec/irisind", FALSE));

    /* Exec allowlist and env markers. */
    assert(native_marble_roothide_exec_allowlisted(
        "/private/var/containers/Bundle/Application/.jbroot-2B41EA74649BD4DF/Applications/Sileo.app/Sileo", "Sileo"));
    assert(!native_marble_roothide_exec_allowlisted(
        "/private/var/containers/Bundle/Application/.jbroot-0000000000000000/Applications/Sileo.app/Sileo", "SileoX"));
    assert(native_marble_roothide_exec_allowlisted(
        "/System/Library/CoreServices/SpringBoard.app/SpringBoard", "SpringBoard"));
    assert(!native_marble_roothide_exec_allowlisted(
        "/private/var/containers/Bundle/Application/1234/Calculator.app/Calculator", "Calculator"));
    /* User-container basename spoof must not gain the visible view. */
    assert(!native_marble_roothide_exec_allowlisted(
        "/private/var/containers/Bundle/Application/1234/Sileo.app/Sileo", "Sileo"));
    assert(!native_marble_roothide_exec_allowlisted(
        "/private/var/containers/Bundle/Application/1234/SpringBoard.app/SpringBoard", "SpringBoard"));
    assert(!native_marble_roothide_exec_allowlisted(
        "/System/Library/CoreServices/SpringBoard.app/../evil", "SpringBoard"));
    const char env1[] = "HOME=/var/mobile\0__MARBLE_JBROOT=/private/var/containers/Bundle/Application/.jbroot-2B41EA74649BD4DF\0";
    assert(native_marble_roothide_env_injected(env1, sizeof(env1)));
    const char env2[] = "DYLD_INSERT_LIBRARIES=/private/var/containers/Bundle/Application/.jbroot-2B41EA74649BD4DF/usr/lib/roothideinit.dylib\0";
    assert(native_marble_roothide_env_injected(env2, sizeof(env2)));
    const char env3[] = "DYLD_INSERT_LIBRARIES=/usr/lib/libfoo.dylib\0";
    assert(!native_marble_roothide_env_injected(env3, sizeof(env3)));
    const char env4[] = "HOME=/var/mobile\0";
    assert(!native_marble_roothide_env_injected(env4, sizeof(env4)));
    /* User-controlled env must not self-mark without the randomized valid jbroot. */
    const char env5[] = "__MARBLE_JBROOT=/var/jb\0";
    assert(!native_marble_roothide_env_injected(env5, sizeof(env5)));
    const char env6[] = "DYLD_INSERT_LIBRARIES=/usr/lib/roothideinit.dylib\0";
    assert(!native_marble_roothide_env_injected(env6, sizeof(env6)));
    const char env7[] = "DYLD_INSERT_LIBRARIES=/usr/lib/TweakInject.dylib\0";
    assert(!native_marble_roothide_env_injected(env7, sizeof(env7)));

    /* Bootargs filtering hides RootHide/appsync/board policy tokens. */
    char filtered[128];
    assert(native_marble_roothide_filter_bootargs(
        "marble-roothide=1 appsync=1 console=serial marble-wifi-service=1 foo=bar",
        filtered, sizeof(filtered)) == strlen("console=serial foo=bar"));
    assert(strcmp(filtered, "console=serial foo=bar") == 0);
    assert(native_marble_roothide_filter_bootargs("", filtered, sizeof(filtered)) == 0);
    assert(native_marble_roothide_filter_bootargs("appsyncx=1 appsync=0", filtered, sizeof(filtered)) ==
           strlen("appsyncx=1"));
    assert(strcmp(filtered, "appsyncx=1") == 0);
    assert(native_marble_roothide_filter_bootargs("marble-roothide=1", filtered, sizeof(filtered)) == 0);
    assert(filtered[0] == '\0');
    /* A token that does not fit is dropped rather than truncated. */
    assert(native_marble_roothide_filter_bootargs("console=serial marble-roothide=1", filtered, 12) == 0);
    assert(filtered[0] == '\0');
    assert(native_marble_roothide_filter_bootargs("foo=bar marble-roothide=1 baz=1", filtered, 12) ==
           strlen("foo=bar"));
    assert(strcmp(filtered, "foo=bar") == 0);

    assert(native_marble_roothide_inject_denied("launchd"));
    assert(native_marble_roothide_inject_denied("amfid"));
    assert(native_marble_roothide_inject_denied("marble-dropbear"));
    assert(native_marble_roothide_inject_denied("marble-ssh-shell"));
    assert(native_marble_roothide_inject_denied("marble-ssh-dash"));
    assert(native_marble_roothide_inject_denied("sftp-server"));
    assert(native_marble_roothide_inject_denied("irisind"));
    assert(!native_marble_roothide_inject_denied("SpringBoard"));
    assert(!native_marble_roothide_inject_denied("Calculator"));

    puts("PASS: MarbleRootHidePolicy27 validation, gating, hiding, marking, and deny-list");
    return 0;
}
''')
    exe = td / 'test'
    subprocess.run(['xcrun', 'clang', '-std=c11', '-O1', '-g', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-DMARBLE_ROOTHIDE_HOST_TEST=1',
                    '-I', str(ROOT / 'package/runtime'), str(test_c), '-o', str(exe)], check=True)
    subprocess.run([str(exe)], check=True)
