# Micro-controller clock synchronization
#
# Copyright (C) 2016-2018  Kevin O'Connor <kevin@koconnor.net>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import logging, math

RTT_AGE = .000010 / (60. * 60.)
DECAY = 1. / 30.
TRANSMIT_EXTRA = .001

class ClockSync:
    def __init__(self, reactor):
        self.reactor = reactor
        self.serial = None
        self.get_clock_timer = reactor.register_timer(self._get_clock_event)
        self.get_clock_cmd = self.cmd_queue = None
        self.mcu_freq = 1.
        # Tracking of background requests (updated in bg thread)
        self.queries_pending = 0
        # 32bit to 64bit clock conversions (updated in bg thread)
        self.last_clock = 0
        # Round-trip-time tracking (bg thread)
        self.raw_rtt_avg = self.rtt_avg = 0.
        # Linear regression of mcu clock and system time (bg thread)
        self.time_avg = self.time_variance = 0.
        self.clock_avg = self.clock_covariance = 0.
        self.residual_variance = 0.
        # Minimum round-trip-time tracking (bg thread)
        self.min_half_rtt = 999999999.9
        self.min_rtt_time = 0.
        # System clock to mcu clock estimation (updated in bg thread)
        self.clock_est = (0., 0., 0.)
    def connect(self, serial):
        self.serial = serial
        self.mcu_freq = serial.msgparser.get_constant_float('CLOCK_FREQ')
        # Load initial clock and frequency
        while 1:
            params = serial.send_with_response('get_uptime', 'uptime')
            if params['#sent_time']:
                break
        self.last_clock = (params['high'] << 32) | params['clock']
        self.clock_avg = self.last_clock
        sent_time = params['#sent_time']
        receive_time = params['#receive_time']
        self.rtt_avg = receive_time - sent_time
        self.time_avg = sent_time
        self.clock_est = (self.time_avg, self.clock_avg, self.mcu_freq)
        self.residual_variance = 0.
        self.raw_rtt_avg = 999999.9
        # Enable periodic get_clock timer
        for i in range(8):
            self.reactor.pause(self.reactor.monotonic() + 0.050)
            params = serial.send_with_response('get_clock', 'clock')
            self._handle_clock(params)
        self.raw_rtt_avg = self.rtt_avg
        self.get_clock_cmd = serial.get_msgparser().create_command('get_clock')
        self.cmd_queue = serial.alloc_command_queue()
        serial.register_response(self._handle_clock, 'clock')
        self.reactor.update_timer(self.get_clock_timer, self.reactor.NOW)
    def connect_file(self, serial, pace=False):
        self.serial = serial
        self.mcu_freq = serial.msgparser.get_constant_float('CLOCK_FREQ')
        self.clock_est = (0., 0., self.mcu_freq)
        freq = 1000000000000.
        if pace:
            freq = self.mcu_freq
        serial.set_clock_est(freq, self.reactor.monotonic(), 0)
    # MCU clock querying (_handle_clock is invoked from background thread)
    def _get_clock_event(self, eventtime):
        self.serial.raw_send(self.get_clock_cmd, 0, 0, self.cmd_queue)
        self.queries_pending += 1
        # Use an unusual time for the next event so clock messages
        # don't resonate with other periodic events.
        return eventtime + .9839
    def _update_rtt(self, rtt):
        # Calculate weight (give lower weight to high latency messages)
        weight = max(0., min(1., (self.raw_rtt_avg / rtt)**2))
        # Update raw round-trip-time statistics (not weighted)
        diff_raw_rtt = rtt - self.raw_rtt_avg
        self.raw_rtt_avg += DECAY * diff_raw_rtt
        # Update weighted round-trip-time statistics
        decay = DECAY * weight
        diff_rtt = rtt - self.rtt_avg
        self.rtt_avg += decay * diff_rtt
        return weight
    def _update_regression(self, sample_time, clock, weight):
        # Calculate expected clock for the given sample_time
        old_freq = self.clock_est[2] # self.clock_covariance/self.time_variance
        exp_clock = (sample_time - self.time_avg) * old_freq + self.clock_avg
        # Add clock and sample_time to linear regression
        decay = DECAY * weight
        omdecay = 1. - decay
        diff_time = sample_time - self.time_avg
        self.time_avg += decay * diff_time
        self.time_variance = omdecay * (
            self.time_variance + diff_time**2 * decay)
        diff_clock = clock - self.clock_avg
        self.clock_avg += decay * diff_clock
        self.clock_covariance = omdecay * (
            self.clock_covariance + diff_time * diff_clock * decay)
        # Calculate new expected clock and track residual errors
        new_freq = self.clock_covariance/self.time_variance
        new_exp_clock = (sample_time - self.time_avg)*new_freq + self.clock_avg
        self.residual_variance = (omdecay * self.residual_variance
                                  + (decay * (clock - exp_clock)
                                     * (clock - new_exp_clock)))
        return new_freq, math.sqrt(max(0., self.residual_variance))
    def _update_best_rtt(self, sent_time, receive_time):
        # Check if this is the best round-trip-time seen so far
        half_rtt = .5 * (receive_time - sent_time)
        aged_rtt = (sent_time - self.min_rtt_time) * RTT_AGE
        if half_rtt < self.min_half_rtt + aged_rtt:
            self.min_half_rtt = half_rtt
            self.min_rtt_time = sent_time
            logging.debug("new minimum rtt %.3f: hrtt=%.6f freq=%d",
                          sent_time, half_rtt, self.clock_est[2])
    def _handle_clock(self, params):
        self.queries_pending = 0
        # Extend clock to 64bit
        last_clock = self.last_clock
        clock_delta = (params['clock'] - last_clock) & 0xffffffff
        self.last_clock = clock = last_clock + clock_delta
        # Determine message timing
        sent_time = params['#sent_time']
        receive_time = params['#receive_time']
        if not sent_time:
            # sent_time unknown because of 'get_clock' retransmit
            return
        # Track round-trip-time
        rtt = max(0.000000001, receive_time - sent_time)
        weight = self._update_rtt(rtt)
        # Update time to clock regression
        new_freq, new_dev = self._update_regression(sent_time, clock, weight)
        # Update serialqueue message release timing
        self.serial.set_clock_est(new_freq, self.time_avg + TRANSMIT_EXTRA,
                                  int(self.clock_avg - 3. * new_dev))
        # Update time translation (mainly for multi-mcu synchronization)
        self._update_best_rtt(sent_time, receive_time)
        self.clock_est = (self.time_avg + self.min_half_rtt,
                          self.clock_avg, new_freq)
    # clock frequency conversions
    def print_time_to_clock(self, print_time):
        return int(print_time * self.mcu_freq)
    def clock_to_print_time(self, clock):
        return clock / self.mcu_freq
    # system time conversions
    def get_clock(self, eventtime):
        sample_time, clock, freq = self.clock_est
        return int(clock + (eventtime - sample_time) * freq)
    def estimate_clock_systime(self, reqclock):
        sample_time, clock, freq = self.clock_est
        return float(reqclock - clock)/freq + sample_time
    def estimated_print_time(self, eventtime):
        return self.clock_to_print_time(self.get_clock(eventtime))
    # misc commands
    def clock32_to_clock64(self, clock32):
        last_clock = self.last_clock
        clock_diff = (clock32 - last_clock) & 0xffffffff
        clock_diff -= (clock_diff & 0x80000000) << 1
        return last_clock + clock_diff
    def is_active(self):
        return self.queries_pending <= 4
    def dump_debug(self):
        sample_time, clock, freq = self.clock_est
        return ("clocksync state: mcu_freq=%d last_clock=%d"
                " clock_est=(%.3f %d %.3f) min_half_rtt=%.6f min_rtt_time=%.3f"
                " time_avg=%.3f(%.3f) clock_avg=%.3f(%.3f)"
                " pred_variance=%.3f" % (
                    self.mcu_freq, self.last_clock, sample_time, clock, freq,
                    self.min_half_rtt, self.min_rtt_time,
                    self.time_avg, self.time_variance,
                    self.clock_avg, self.clock_covariance,
                    self.residual_variance))
    def stats(self, eventtime):
        sample_time, clock, freq = self.clock_est
        return "freq=%d" % (freq,)
    def calibrate_clock(self, print_time, eventtime):
        return (0., self.mcu_freq)

# Clock syncing code for secondary MCUs (whose clocks are sync'ed to a
# primary MCU)
class SecondarySync(ClockSync):
    def __init__(self, reactor, main_sync):
        ClockSync.__init__(self, reactor)
        self.main_sync = main_sync
        self.clock_adj = (0., 1.)
        self.last_sync_time = 0.
    def connect(self, serial):
        ClockSync.connect(self, serial)
        self.clock_adj = (0., self.mcu_freq)
        curtime = self.reactor.monotonic()
        main_print_time = self.main_sync.estimated_print_time(curtime)
        local_print_time = self.estimated_print_time(curtime)
        self.clock_adj = (main_print_time - local_print_time, self.mcu_freq)
        self.calibrate_clock(0., curtime)
    def connect_file(self, serial, pace=False):
        ClockSync.connect_file(self, serial, pace)
        self.clock_adj = (0., self.mcu_freq)
    # clock frequency conversions
    def print_time_to_clock(self, print_time):
        adjusted_offset, adjusted_freq = self.clock_adj
        return int((print_time - adjusted_offset) * adjusted_freq)
    def clock_to_print_time(self, clock):
        adjusted_offset, adjusted_freq = self.clock_adj
        return clock / adjusted_freq + adjusted_offset
    # misc commands
    def dump_debug(self):
        adjusted_offset, adjusted_freq = self.clock_adj
        return "%s clock_adj=(%.3f %.3f)" % (
            ClockSync.dump_debug(self), adjusted_offset, adjusted_freq)
    def stats(self, eventtime):
        adjusted_offset, adjusted_freq = self.clock_adj
        return "%s adj=%d" % (ClockSync.stats(self, eventtime), adjusted_freq)
    def calibrate_clock(self, print_time, eventtime):
        # Calculate: est_print_time = main_sync.estimatated_print_time()
        ser_time, ser_clock, ser_freq = self.main_sync.clock_est
        main_mcu_freq = self.main_sync.mcu_freq
        est_main_clock = (eventtime - ser_time) * ser_freq + ser_clock
        est_print_time = est_main_clock / main_mcu_freq
        # Determine sync1_print_time and sync2_print_time
        sync1_print_time = max(print_time, est_print_time)
        sync2_print_time = max(sync1_print_time + 4., self.last_sync_time,
                               print_time + 2.5 * (print_time - est_print_time))
        # Calc sync2_sys_time (inverse of main_sync.estimatated_print_time)
        sync2_main_clock = sync2_print_time * main_mcu_freq
        sync2_sys_time = ser_time + (sync2_main_clock - ser_clock) / ser_freq
        # Adjust freq so estimated print_time will match at sync2_print_time
        sync1_clock = self.print_time_to_clock(sync1_print_time)
        sync2_clock = self.get_clock(sync2_sys_time)
        adjusted_freq = ((sync2_clock - sync1_clock)
                         / (sync2_print_time - sync1_print_time))
        adjusted_offset = sync1_print_time - sync1_clock / adjusted_freq
        # Apply new values
        self.clock_adj = (adjusted_offset, adjusted_freq)
        self.last_sync_time = sync2_print_time
        return self.clock_adj
