"""Compile only the pure timing comparator, never the KernelSnitch runtime."""
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


class TimingCompareTests(unittest.TestCase):
    def test_comparison_sign_and_qsort_order(self):
        compiler = shutil.which("cc")
        if compiler is None:
            self.skipTest("timing comparator regression requires a host C compiler (cc)")
        source = (Path(__file__).resolve().parents[1] /
                  "src/core/kernelsnitch/kernelsnitch.h").read_text()
        functions = re.findall(
            r"^static int __compare\(const void \*a, const void \*b\)\n\{.*?^\}",
            source, re.MULTILINE | re.DOTALL,
        )
        self.assertEqual(len(functions), 1)
        # Use the caller's array type, not a separately maintained comparator copy.
        types = re.findall(r"\b(size_t|uint64_t) __times\[REPEAT_MEASUREMENT\];", source)
        self.assertEqual(len(types), 1)
        self.assertIn(f"qsort(__times, REPEAT_MEASUREMENT, sizeof({types[0]}), __compare);", source)
        program = "#include <stddef.h>\n#include <stdint.h>\n#include <limits.h>\n"
        program += "#include <stdio.h>\n#include <stdlib.h>\n#include <string.h>\n"
        program += functions[0] + f"\ntypedef {types[0]} sample_t;\n" + r'''
int main(void)
{
    const sample_t maximum = (sample_t)-1;
    const sample_t expected[] = {
        0, 0, 1, 1, 2, 2, 3, 3, 4, 5, 6, 7,
        INT_MAX, (sample_t)INT_MAX + 1, maximum - 1, maximum
    };
    const size_t count = sizeof(expected) / sizeof(expected[0]);
    for (size_t i = 0; i < count; ++i) {
        for (size_t j = 0; j < count; ++j) {
            int want = expected[i] == expected[j] ? 0 : (i < j ? -1 : 1);
            int got = __compare(&expected[i], &expected[j]);
            if ((got > 0) - (got < 0) != want) {
                fputs("incorrect comparison sign\n", stderr);
                return 1;
            }
        }
    }
    if (sizeof(sample_t) > sizeof(uint32_t)) {
        sample_t low = 7, high = (sample_t)UINT32_MAX + 1 + low;
        if (__compare(&low, &high) >= 0 || __compare(&high, &low) <= 0) {
            fputs("upper sample bits lost\n", stderr);
            return 1;
        }
    }
    for (size_t reverse = 0; reverse < 2; ++reverse) {
        for (size_t rotation = 0; rotation < count; ++rotation) {
            sample_t samples[16];
            for (size_t i = 0; i < count; ++i) {
                size_t index = (i + rotation) % count;
                samples[i] = expected[reverse ? count - 1 - index : index];
            }
            qsort(samples, count, sizeof(samples[0]), __compare);
            if (memcmp(samples, expected, sizeof(expected)) != 0) {
                fputs("incorrect qsort order\n", stderr);
                return 1;
            }
            sample_t sum = 0;
            for (size_t i = 0; i < 8; ++i)
                sum += samples[i];
            if (sum != 12) {
                fputs("incorrect lowest-eight samples\n", stderr);
                return 1;
            }
        }
    }
    return 0;
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            test, executable = root / "compare.c", root / "compare"
            test.write_text(program)
            built = subprocess.run(
                [compiler, "-std=c11", "-Wall", "-Wextra", "-Werror", "-O2",
                 str(test), "-o", str(executable)],
                capture_output=True, text=True,
            )
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            result = subprocess.run([str(executable)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
