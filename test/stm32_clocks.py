# Test crystal selection and the STM32F0 internal oscillator trim
#
# Copyright (C) 2026  Madison Steiner
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from pathlib import Path
import subprocess
import tempfile
import unittest


def source(series):
    return Path('src/stm32/stm32%s.c' % series).read_text()


class TestClocks(unittest.TestCase):
    def test_crystals(self):
        # Check the preprocessor diagnostics without device headers.
        for model, mhz in [('F042', 48), ('F103', 72), ('F446', 180),
                           ('F765', 216), ('G071', 64), ('G431', 170),
                           ('L412', 80)]:
            series = model[:2].lower()
            code = '\n'.join(line for line in source(series).splitlines()
                             if not line.lstrip().startswith('#include'))
            args = ['cc', '-E', '-x', 'c', '-',
                    '-DCONFIG_MACH_STM32%s=1' % model,
                    '-DCONFIG_CLOCK_FREQ=%d' % (mhz * 1000000)]
            for ref in (8, 12, 16, 20, 24, 25):
                with self.subTest(series=series, ref=ref):
                    flag = '-DCONFIG_CLOCK_REF_FREQ=%d' % (ref * 1000000)
                    result = subprocess.run(args + [flag], input=code,
                                            capture_output=True, text=True)
                    if ref == 25 or (ref == 20 and series in ('f0', 'f1')):
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn('requested clock rate', result.stderr)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)

    def test_hsi_trim(self):
        # Run the clock selection branch up to the first PLL write.
        src = source('f0')
        begin = src.index('uint32_t cfgr;', src.index('pll_setup(void)'))
        end = src.index('RCC->CFGR = cfgr;', begin)
        code = """
#include <assert.h>
#include <stdint.h>
#define CONFIG_CLOCK_FREQ 48000000
#define CONFIG_CLOCK_REF_FREQ 8000000
#define RCC_CR_HSITRIM_Pos 3
#define RCC_CR_HSITRIM (31u << 3)
#define RCC_CR_HSEON (1u << 16)
#define RCC_CFGR_PLLSRC_HSE_PREDIV (1u << 16)
#define RCC_CFGR_PLLSRC_HSI_DIV2 0
#define RCC_CFGR_PLLMUL_Pos 18
#define CONFIG_STM32_CLOCK_REF_INTERNAL internal
#define CONFIG_STM32F0_TRIM trim
static void check(int internal, unsigned trim) {
    struct { uint32_t CR; } regs = { 1u | (16u << 3) }, *RCC = &regs;
""" + src[begin:end] + """
    if (internal)
        assert(RCC->CR == (1u | (trim << 3)));
    else
        assert(RCC->CR == (1u | (16u << 3) | RCC_CR_HSEON));
}
int main(void) {
    for (unsigned i = 0; i < 32; i++) {
        check(1, i);
        check(0, i);
    }
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            exe = tmp + '/trim'
            subprocess.run(['cc', '-x', 'c', '-', '-o', exe], input=code,
                           text=True, check=True)
            subprocess.run([exe], check=True)


if __name__ == '__main__':
    unittest.main()
