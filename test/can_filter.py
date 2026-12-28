# Check classic FDCAN filter words and the extended CAN identifier flag
#
# Copyright (C) 2026  Madison Steiner
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# python3 test/can_filter.py

from pathlib import Path
import subprocess
import sys
import tempfile


HEADER = """
#include <assert.h>
#include "src/generic/canbus.h"
static struct { uint32_t FLS[3]; } MSG_RAM;
"""

TEST = """
int
main(void)
{
    uint32_t eff = CANMSG_ID_EFF;
    assert(eff == 0x80000000u);
    assert(!(eff & CANMSG_ID_RTR));
    for (uint32_t id = 0; id < 2048; id++) {
        for (uint32_t i = 0; i < 3; i++) {
            MSG_RAM.FLS[i] = 0;
            can_filter(i, id);
            // Classic filter, FIFO 0, all eleven identifier bits masked.
            assert(MSG_RAM.FLS[i] == (0x880007ffu | (id << 16)));
        }
    }
    return 0;
}
"""


def check_filter(tmp, board):
    src = (Path('src') / board / 'fdcan.c').read_text()
    start = src.index('static void\ncan_filter(')
    function = src[start:src.index('\n}', start) + 2]
    source = '\n'.join([HEADER, function, TEST])
    exe = Path(tmp) / board
    subprocess.run(['gcc', '-std=gnu11', '-O1', '-fsanitize=shift',
                    '-x', 'c', '-', '-o', exe], input=source,
                   text=True, check=True)
    result = subprocess.run([exe], stderr=subprocess.PIPE, text=True)
    if result.stderr:
        sys.stderr.write('%s\n%s' % (board, result.stderr))
    return bool(result.stderr or result.returncode)


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp:
        results = [check_filter(tmp, board)
                   for board in ('atsam', 'atsamd', 'stm32')]
        sys.exit(any(results))
