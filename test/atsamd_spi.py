# Test the ATSAMD SPI clock divider with a host compiler.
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
    expected = next((b for b in range(256) if 2 * (b + 1) * rate >= clock),
                    255)
    actual = divider(clock, rate)
    if actual != expected:
        raise AssertionError((clock, rate, actual, expected))


def main():
    # Compile the calculation without peripheral access.
    src = Path('src/atsamd/spi.c').read_text()
    body = src.split('SercomSpi *ss = &sercom->SPI;', 1)[1]
    body = body.split('spi_init(bus,', 1)[0]
    body = body.replace('sercom_get_pclock_frequency(bus)', 'clock')
    code = ('#include <stdint.h>\n'
            'uint32_t divider(uint32_t clock, uint32_t rate) {\n'
            + body + 'return baud;\n}\n')
    with tempfile.TemporaryDirectory() as tmp:
        lib = tmp + '/divider.so'
        subprocess.run(['cc', '-x', 'c', '-', '-shared', '-fPIC', '-o', lib],
                       input=code, text=True, check=True)
        divider = ctypes.CDLL(lib).divider
        divider.argtypes = (ctypes.c_uint32, ctypes.c_uint32)
        divider.restype = ctypes.c_uint32
        for clock in (48000000, 60000000, 120000000):
            for rate in (5000000, 25000000, 1, 0xffffffff, 0x80000000, 0):
                check(divider, clock, rate)
            for d in range(1, 257):
                for offset in (-1, 0, 1):
                    check(divider, clock, clock // (2 * d) + offset)


if __name__ == '__main__':
    main()
