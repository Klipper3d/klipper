# Test the ATSAM SPI clock divider with a host compiler.
#
# Copyright (C) 2026  Madison Steiner
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import ctypes
from pathlib import Path
import subprocess
import tempfile


def check(divider, clock, rate):
    # Select the fastest allowed setting, saturating at the slowest.
    expected = next((d for d in range(2, 256) if d * rate >= clock), 255)
    actual = divider(clock, rate)
    if actual != expected:
        raise AssertionError((clock, rate, actual, expected))


def main():
    # Compile the calculation without peripheral access.
    src = Path('src/atsam/spi.c').read_text()
    start = src.index('uint32_t clockDiv, ')
    body = src[start:src.index('/******', start)]
    body = body.replace('get_pclock_frequency(ID_USART0)', 'clock')
    code = ('#include <stdint.h>\n'
            'uint32_t divider(uint32_t clock, uint32_t rate) {\n'
            + body + 'return clockDiv;\n}\n')
    with tempfile.TemporaryDirectory() as tmp:
        lib = tmp + '/divider.so'
        subprocess.run(['cc', '-x', 'c', '-', '-shared', '-fPIC', '-o', lib],
                       input=code, text=True, check=True)
        divider = ctypes.CDLL(lib).divider
        divider.argtypes = (ctypes.c_uint32, ctypes.c_uint32)
        divider.restype = ctypes.c_uint32
        # Include a synthetic odd clock. Its floor(clock / 2) request
        # requires divisor 3, while exact halves use divisor 2.
        count = 0
        for clock in (84000000, 84000001, 120000000, 150000000):
            rates = {0, 1, 0xffffffff}
            for d in range(2, 256):
                for offset in (-1, 0, 1):
                    rates.add(clock // d + offset)
            for rate in sorted(rates):
                check(divider, clock, rate)
            count += len(rates)
        print("Checked %d distinct clock and rate pairs" % count)


if __name__ == '__main__':
    main()
