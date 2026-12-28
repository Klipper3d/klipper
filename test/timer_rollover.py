# Check tick rollover in the Linux and simulator clock conversions
#
# Copyright (C) 2026  Madison Steiner
#
# This file may be distributed under the terms of the GNU GPLv3 license.

from pathlib import Path
import subprocess
import tempfile


def timer_function(board, name):
    # Compile just the conversion with a simulated 32-bit time_t.
    src = (Path('src') / board / 'timer.c').read_text()
    signature = src.index('\n' + name + '(')
    start = src.rindex('\n', 0, signature) + 1
    return src[start:src.index('\n}', signature) + 2]


CLOCK = """
#include <assert.h>
#include <stdint.h>
#define NSECS_PER_TICK (1000000000 / CONFIG_CLOCK_FREQ)
struct timespec { int32_t tv_sec, tv_nsec; };
static struct timespec now;
#ifdef LINUX_TIMER
static struct { int32_t start_sec; } TimerInfo = { 1 };
#else
#define clock_gettime(id, ts) (*(ts) = now)
#endif
"""

TEST = """
int
main(void)
{
    // Cover startup, signed overflow, counter wrap and long uptime.
    uint64_t ticks[] = { 1, CONFIG_CLOCK_FREQ, 1ULL << 31, 1ULL << 32,
                         (1ULL << 32) + CONFIG_CLOCK_FREQ,
                         86400ULL * CONFIG_CLOCK_FREQ };
    for (unsigned i = 0; i < sizeof(ticks) / sizeof(ticks[0]); i++) {
        uint64_t ns = ticks[i] * NSECS_PER_TICK;
        for (uint64_t t = ns - 1; t <= ns + NSECS_PER_TICK; t++) {
            now.tv_sec = t / 1000000000;
            now.tv_nsec = t % 1000000000;
            uint32_t expected = t / NSECS_PER_TICK;
#ifdef LINUX_TIMER
            // Linux sets start_sec one second ahead at startup.
            assert(timespec_to_time(now) == expected - CONFIG_CLOCK_FREQ);
#else
            assert(get_system_time() == expected);
#endif
        }
    }
    return 0;
}
"""


def run(tmp, board, function, freq):
    exe = Path(tmp) / board
    source = '\n'.join([CLOCK, timer_function(board, function), TEST])
    flags = ['-fsanitize=signed-integer-overflow,float-cast-overflow',
             '-fno-sanitize-recover=all', '-DCONFIG_CLOCK_FREQ=%d' % freq]
    if board == 'linux':
        flags.append('-DLINUX_TIMER')
    subprocess.run(['gcc', '-O2', '-x', 'c', '-', '-o', exe] + flags,
                   input=source, text=True, check=True)
    return subprocess.call([exe])


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp:
        linux = run(tmp, 'linux', 'timespec_to_time', 50000000)
        sim = run(tmp, 'simulator', 'get_system_time', 20000000)
        raise SystemExit(bool(linux or sim))
