"""Exercise the Linux skinning translator with synthetic control flow, without game data."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
DXVK = ROOT / 'deps/linux-toolchain/dxvk-headers/include/native'

HARNESS = r"""
#include <assert.h>
#include <stdlib.h>
#include <string.h>
#include "gpu_shader.h"
_Noreturn void rt_fatal(const char *fmt, ...) { (void)fmt; abort(); }

static u64 branch(int delta, int pred) {
    return 0xe24000000000000full | ((u64)(delta & 0xffffff) << 20) | ((u64)pred << 16);
}

int main(void) {
    // Two loops. The second has an if/else, including a branch across a scheduling word.
    u64 w[28] = {0};
    w[11] = 0x010000000017f000ull;  // MOV32I r0, 1
    w[12] = branch(-16, 8);
    w[13] = branch(24, 0);
    w[15] = 0x010000000027f001ull;
    w[16] = branch(16, 7);
    w[17] = 0x010000000037f002ull;
    w[19] = branch(-56, 9);
    w[20] = 0xe30000000007000full;
    ShaderInfo info;
    u32 local[3] = {256, 1, 1};
    char *fast = shader_hlsl_skin2((u8 *)w, sizeof w, local, &info);
    assert(!info.unsupported[0] && !strstr(fast, "switch (pc_)"));
    assert(strstr(fast, "LMEM_WORDS 8u"));
    const char *a = strstr(fast, "} else {");
    assert(a && strstr(a + 1, "} else {"));
    free(fast);

    char *plain = shader_hlsl_cs((u8 *)w, sizeof w, local, 0, &info, NULL, NULL);
    assert(strstr(plain, "switch (pc_)") && strstr(plain, "LMEM_WORDS 256u"));
    free(plain);

    // A branch out of the second loop must fall back before emitting a partial body.
    w[13] = branch(48, 0);
    fast = shader_hlsl_skin2((u8 *)w, sizeof w, local, &info);
    plain = shader_hlsl_cs((u8 *)w, sizeof w, local, 0, &info, NULL, NULL);
    assert(!strcmp(fast, plain));
    free(fast);
    free(plain);
}
"""


@unittest.skipUnless(sys.platform.startswith('linux') and shutil.which('clang') and
                     (DXVK / 'windows/windows_base.h').is_file(), 'requires the Linux build headers')
class Skinning(unittest.TestCase):
    def test_specialized_and_fallback_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / 'check'
            subprocess.run(['clang', '-fms-extensions', '-Wno-ignored-attributes', '-Wno-format',
                            '-Iruntime', '-Iruntime/linux/include', '-I', DXVK / 'windows',
                            '-I', DXVK / 'directx', 'runtime/gpu_shader.c', '-x', 'c', '-',
                            '-o', exe, '-pthread'], cwd=ROOT, input=HARNESS, text=True, check=True)
            subprocess.run([exe], cwd=tmp, timeout=20, check=True)
