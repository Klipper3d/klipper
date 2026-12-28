# Check GPIO, peripheral clock and watchdog masks on a host compiler.
#
# Copyright (C) 2026  Madison Steiner
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# python3 test/gpio_masks.py
from pathlib import Path
import subprocess
import tempfile


# Extract the calculations without including the device registers.
def expression(path, prefix):
    src = Path('src', path).read_text()
    start = src.index(prefix) + len(prefix)
    return src[start:src.index(';', start)]


def checks():
    for path in ('atsam/internal.h', 'atsamd/internal.h',
                 'lpc176x/internal.h', 'pru/gpio.c'):
        src = Path('src', path).read_text()
        prefix = '#define GPIO2BIT('
        yield next(s for s in src.splitlines() if s.startswith(prefix))
        yield 'assert(GPIO2BIT(pin) == expected);'
        yield '#undef GPIO2BIT'
    for name in ('clock', 'samc21_clock', 'samd51_clock'):
        value = expression('atsamd/%s.c' % name, 'pm_bit = ')
        yield 'assert((%s) == expected);' % value
    for reg in ('OUTSET', 'OUTCLR'):
        value = expression('atsamd/gpio.c', 'pg->%s.reg = ' % reg)
        yield 'assert((%s) == expected);' % value
    for prefix in ('uint32_t sel_bits = ', 'uint32_t mode = '):
        yield prefix + expression('lpc176x/gpio.c', prefix) + ';'
    yield 'assert(sel_bits == (uint32_t)func << pin_pos);'
    yield 'assert(mask == ~(3u << pin_pos));'
    yield 'assert(mode == (pull_up > 0 ? 0u : pull_up ? 3u : 2u) << pin_pos);'
    lock = expression('lpc176x/main.c', 'LPC_WDT->WDCLKSEL = ')
    yield 'assert((%s) == 0x80000000u);' % lock


def main():
    code = """
#include <stdint.h>
#include <assert.h>
int main(void) {
    for (uint32_t pin = 0; pin < 64; pin++)
        for (int func = 0; func < 4; func++)
            for (int pull_up = -1; pull_up <= 1; pull_up++) {
                uint32_t bit = pin % 32, pin_pos = (pin % 16) * 2;
                int32_t pm_id = pin;
                uint32_t expected = 1u << bit;
""" + '\n'.join(checks()) + """
            }
}
"""
    with tempfile.TemporaryDirectory() as tmp:
        exe = tmp + '/masks'
        subprocess.run(['cc', '-x', 'c', '-', '-std=gnu11', '-fsanitize=shift',
                        '-fno-sanitize-recover=shift', '-o', exe],
                       input=code, text=True, check=True)
        subprocess.run([exe], check=True)


if __name__ == '__main__':
    main()
