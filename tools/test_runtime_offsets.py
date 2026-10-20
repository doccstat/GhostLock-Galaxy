"""Host-only offset selection checks; no payload or device operations."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class RuntimeOffsetTests(unittest.TestCase):
    def test_task_usage_override_and_fallback(self):
        compiler = shutil.which("cc")
        if compiler is None:
            self.skipTest("runtime offset regression requires a host C compiler (cc)")
        core = Path(__file__).resolve().parents[1] / "src/core"
        program = r'''
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "target.h"
enum { default_usage = FAKE_TASK_USAGE_OFF };
#include "runtime_struct_offsets.h"

const struct kernel_offsets *active_offsets;

static int check_usage(uint32_t expected)
{
    uint32_t actual = FAKE_TASK_USAGE_OFF;
    if (actual == expected)
        return 0;
    fprintf(stderr, "task usage offset: got %#x, expected %#x\n", actual, expected);
    return 1;
}

int main(void)
{
    if (default_usage != 0x40 || check_usage(default_usage))
        return 1;
    struct kernel_offsets custom = {0};
    active_offsets = &custom;
    if (check_usage(default_usage))
        return 1;
    custom.task_usage = 0x68;
    if (check_usage(0x68))
        return 1;
    custom.task_usage = 0;
    if (check_usage(default_usage))
        return 1;

    const struct kernel_offsets layouts[] = {
        {STRUCT_OFFSETS_5_15}, {STRUCT_OFFSETS_6_1},
        {STRUCT_OFFSETS_6_6}, {STRUCT_OFFSETS_6_12}
    };
    const uint32_t expected[] = {0x38, 0x40, 0x40, 0x40};
    for (size_t i = 0; i < sizeof(layouts) / sizeof(layouts[0]); ++i) {
        active_offsets = &layouts[i];
        if (check_usage(expected[i]))
            return 1;
    }

    const char *folds[] = {
        "6.1.145-android14-11-3254009-abF9560ZCS4DZG3",
        "6.1.145-android14-11-33418572-abF956USQS4DZG3"
    };
    for (size_t i = 0; i < sizeof(folds) / sizeof(folds[0]); ++i) {
        unsigned found = 0;
        for (const struct kernel_offsets *p = known_offsets; p->uname_r; ++p) {
            if (strcmp(p->uname_r, folds[i]) == 0) {
                active_offsets = p;
                if (p->task_usage != 0 || check_usage(default_usage))
                    return 1;
                ++found;
            }
        }
        if (found != 1)
            return 1;
    }
    active_offsets = NULL;
    return check_usage(default_usage);
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            test, executable = root / "offsets.c", root / "offsets"
            test.write_text(program)
            built = subprocess.run(
                [compiler, "-std=c11", "-Wall", "-Wextra", "-Werror", "-O2",
                 "-I", str(core), str(test), "-o", str(executable)],
                capture_output=True, text=True,
            )
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            result = subprocess.run([str(executable)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
