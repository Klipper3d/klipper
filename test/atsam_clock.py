# Check ATSAM peripheral clock masks and reset keys
#
# Copyright (C) 2026  Madison Steiner
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# python3 test/atsam_clock.py

from pathlib import Path
import subprocess
import sys
import tempfile


REGISTERS = """
#include <assert.h>
#include <stdint.h>
static struct {
    uint32_t PMC_PCER0, PMC_PCER1, PMC_PCSR0, PMC_PCSR1;
} pmc;
#define PMC (&pmc)
#define RSTC_CR_KEY_Pos 24
#define RSTC_CR_PROCRST 1u
#define RSTC_CR_PERRST 4u
"""

TEST = """
int
main(void)
{
    for (uint32_t id = 0; id < 64; id++) {
        uint32_t mask = 1u << (id % 32);
        pmc.PMC_PCER0 = pmc.PMC_PCER1 = 0;
        enable_pclock(id);
        assert(pmc.PMC_PCER0 == (id < 32 ? mask : 0));
        assert(pmc.PMC_PCER1 == (id < 32 ? 0 : mask));
        pmc.PMC_PCSR0 = pmc.PMC_PCER0;
        pmc.PMC_PCSR1 = pmc.PMC_PCER1;
        assert(is_enabled_pclock(id));
        pmc.PMC_PCSR0 = ~pmc.PMC_PCSR0;
        pmc.PMC_PCSR1 = ~pmc.PMC_PCSR1;
        assert(!is_enabled_pclock(id));
    }
    uint32_t reset = RST_PARAMS;
    assert(reset == (CONFIG_MACH_SAME70 ? 0xa5000001u : 0xa5000005u));
    return 0;
}
"""


def main():
    src = Path('src/atsam/main.c').read_text()
    start = src.index('int\nis_enabled_pclock(')
    clocks = src[start:src.index('\n}', src.index('\nenable_pclock(')) + 2]
    start = src.rindex('#if', 0, src.index('#define RST_PARAMS'))
    reset = src[start:src.index('#endif', start) + len('#endif')]
    source = '\n'.join([REGISTERS, clocks, reset, TEST])
    errors = False
    with tempfile.TemporaryDirectory() as tmp:
        exe = Path(tmp) / 'clock'
        for same70 in (0, 1):
            subprocess.run(['gcc', '-std=gnu11', '-O1', '-fsanitize=shift',
                            '-DCONFIG_MACH_SAME70=%d' % same70,
                            '-x', 'c', '-', '-o', exe], input=source,
                           check=True, text=True)
            # Keep checking after each diagnostic so both banks are tested.
            result = subprocess.run([exe], stderr=subprocess.PIPE, text=True)
            sys.stderr.write(result.stderr)
            errors |= bool(result.stderr or result.returncode)
    return errors


if __name__ == '__main__':
    sys.exit(main())
