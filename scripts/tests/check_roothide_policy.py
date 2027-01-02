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

    assert(native_marble_roothide_hidden_name(".jbroot-2B41EA74649BD4DF", 24, FALSE));
    assert(!native_marble_roothide_hidden_name(".jbroot-2B41EA74649BD4DF", 24, TRUE));
    assert(native_marble_roothide_hidden_name("jbroot", 6, FALSE));
    assert(!native_marble_roothide_hidden_name("Documents", 9, FALSE));

    assert(native_marble_roothide_hidden_path("/private/var/containers/Bundle/Application/.jbroot-2B41EA74649BD4DF/Applications/irisin.app", FALSE));
    assert(!native_marble_roothide_hidden_path("/private/var/containers/Bundle/Application/.jbroot-2B41EA74649BD4DF/Applications/irisin.app", TRUE));
    assert(native_marble_roothide_hidden_path("/private/var/mobile/Containers/Shared/AppGroup/.jbroot-2B41EA74649BD4DF/var", FALSE));
    assert(native_marble_roothide_hidden_path("/private/var/db/marble/jbrand", FALSE));
    assert(native_marble_roothide_hidden_path("/var/jb/usr/lib", FALSE));
    assert(!native_marble_roothide_hidden_path("/private/var/db/timezone", FALSE));
    assert(!native_marble_roothide_hidden_path("/private/var/containers/Bundle/Application/1234/App.app", FALSE));

    assert(native_marble_roothide_inject_denied("launchd"));
    assert(native_marble_roothide_inject_denied("amfid"));
    assert(native_marble_roothide_inject_denied("marble-dropbear"));
    assert(native_marble_roothide_inject_denied("irisind"));
    assert(!native_marble_roothide_inject_denied("SpringBoard"));
    assert(!native_marble_roothide_inject_denied("Calculator"));

    puts("PASS: MarbleRootHidePolicy27 validation, hiding, and deny-list");
    return 0;
}
''')
    exe = td / 'test'
    subprocess.run(['xcrun', 'clang', '-std=c11', '-O1', '-g', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-DMARBLE_ROOTHIDE_HOST_TEST=1',
                    '-I', str(ROOT / 'package/runtime'), str(test_c), '-o', str(exe)], check=True)
    subprocess.run([str(exe)], check=True)
