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


def crystal_flags(model, mhz, ref):
    flags = ['-DCONFIG_MACH_STM32%s=1' % model,
             '-DCONFIG_CLOCK_FREQ=%d' % (mhz * 1000000),
             '-DCONFIG_STM32_CLOCK_REF_INTERNAL=0',
             '-DCONFIG_STM32_CLOCK_REF_%dM=1' % ref,
             '-DCONFIG_CLOCK_REF_FREQ=%d' % (ref * 1000000)]
    if model.startswith('F4'):
        flags.append('-DCONFIG_MACH_STM32F4=1')
    if model == 'F405':
        flags.extend(['-DCONFIG_MACH_STM32F4x5=1',
                      '-DCONFIG_MACH_STM32F401=0'])
    return flags


class TestClocks(unittest.TestCase):
    def test_crystals(self):
        # Check the preprocessor diagnostics without device headers.
        for model, mhz, rejected in [
                ('F042', 48, (20, 25)), ('F103', 72, (20, 25)),
                ('F401', 84, ()), ('F405', 168, ()), ('F446', 180, (25,)),
                ('F765', 216, (25,)), ('G071', 64, (25,)),
                ('G431', 170, (25,)), ('L412', 80, (25,))]:
            series = model[:2].lower()
            code = '\n'.join(line for line in source(series).splitlines()
                             if not line.lstrip().startswith('#include'))
            for ref in (8, 12, 16, 20, 24, 25):
                with self.subTest(model=model, ref=ref):
                    args = ['cc', '-E', '-x', 'c', '-']
                    args.extend(crystal_flags(model, mhz, ref))
                    result = subprocess.run(args, input=code,
                                            capture_output=True, text=True)
                    if ref in rejected:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn('requested clock rate', result.stderr)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)

    def test_f4_25mhz(self):
        # Exercise the shared F401/F405 setup with simulated RCC registers.
        # Their 25 MHz path uses a 1 MHz PLL input instead of the 2 MHz
        # input used by the F446 in the same source file.
        src = source('f4')
        begin = src.index('static void\nenable_clock_stm32f40x(void)')
        end = src.index('static void\nenable_clock_stm32f446(void)', begin)
        code = """
#include <assert.h>
#include <stdint.h>
#define FREQ_USB 48000000
#define RCC_CR_HSEON (1u << 16)
#define RCC_CR_PLLON (1u << 24)
#define RCC_PLLCFGR_PLLSRC_HSE (1u << 22)
#define RCC_PLLCFGR_PLLSRC_HSI 0
#define RCC_PLLCFGR_PLLM_Pos 0
#define RCC_PLLCFGR_PLLN_Pos 6
#define RCC_PLLCFGR_PLLP_Pos 16
#define RCC_PLLCFGR_PLLQ_Pos 24
static struct { uint32_t CR, PLLCFGR; } regs, *RCC = &regs;
""" + src[begin:end] + """
int main(void) {
    enable_clock_stm32f40x();
    assert(RCC->CR == (RCC_CR_HSEON | RCC_CR_PLLON));
    // 25 MHz / 25 * 336, then /4 or /2 for the core and /7 for USB.
    unsigned pllp = CONFIG_MACH_STM32F401 ? 1 : 0;
    assert(RCC->PLLCFGR == (RCC_PLLCFGR_PLLSRC_HSE | 25u | (336u << 6)
                            | (pllp << 16) | (7u << 24)));
}
"""
        for model, mhz in [('F401', 84), ('F405', 168)]:
            with self.subTest(model=model), tempfile.TemporaryDirectory() as d:
                exe = d + '/pll'
                args = ['cc', '-x', 'c', '-', '-o', exe]
                args.extend(crystal_flags(model, mhz, 25))
                subprocess.run(args, input=code, text=True, check=True)
                subprocess.run([exe], check=True)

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
