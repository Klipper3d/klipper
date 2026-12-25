# ADS122C04 Support
#
# Copyright (C) 2024 Gareth Farrington <gareth@waves.ky>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import logging
import time
from . import bulk_sensor, bus

#
# Constants
#
BYTES_PER_SAMPLE = 4  # samples are 4 byte wide signed integers
MAX_SAMPLES_PER_MESSAGE = bulk_sensor.MAX_BULK_MSG_SIZE // BYTES_PER_SAMPLE
UPDATE_INTERVAL = 0.10

# ADS122C04 command bytes
RESET_CMD = 0x06
START_SYNC_CMD = 0x08
POWERDOWN_CMD = 0x02
RDATA_CMD = 0x10
RREG_CMD_START = 0x20
WREG_CMD_START = 0x40
RREG_SHIFT = 2
# Register address is command bits [3:2] (RREG: 0010 rr00, WREG: 0100 rr00);
# the mask must preserve the shifted address bits
RREG_MASK = 0xFC
WREG_MASK = 0xFC

# Flags used by the MCU driver (documentation only on the host)
ADS_PENDING = 0x01
ADS_OVERFLOW = 0x02

# Error codes encoded in the high byte of sample data
SE_READ_TOO_LONG = 1
SE_READ_TOO_LONG_ERROR = SE_READ_TOO_LONG << 24
SE_READ_FAILED = 2
SE_READ_FAILED_ERROR = SE_READ_FAILED << 24

# Register 2 bit 7 is the read-only DRDY conversion-ready flag (TI SBAS751B
# Table 22, p.44). It cannot be written and changes with conversion state,
# so mask it out (0x7F) when verifying a CONFIG2 writeback read.
DRDY_BIT = 1 << 7
REG2_DRDY_MASK = 0x7F

# Internal temperature sensor (datasheet section 8.3.10 "Temperature Sensor")
#   - TS (configuration register 1, bit 0; TI SBAS751B Table 20, p.43)
#     enables temperature sensor mode. While TS=1 the settings of
#     configuration register 0 have no effect and the device uses the
#     internal reference.
#   - Temperature data are a 14-bit two's complement result left-justified
#     in the 24-bit conversion word (bits [23:10]); 1 LSB = 0.03125 C.
TS_MASK = 1 << 0
TEMP_MUX = 0b1100  # MUX[3:0] value requested for the temperature channel
TEMP_DATA_SHIFT = 10
TEMP_CODE_MASK = 0x3FFF
TEMP_SIGN_BIT = 1 << 13
TEMP_CODE_RANGE = 1 << 14
TEMP_LSB_C = 0.03125
# Minimum wait after switching to temperature mode (~20 ms)
TEMP_SETTLE_TIME = 0.020


class ADS122C04:
    def __init__(self, config):
        self.printer = printer = config.get_printer()
        self.name = config.get_name().split()[-1]
        self.last_error_count = 0
        self.consecutive_fails = 0
        self._sensor_errors = {}
        # Chip options
        # Gain
        self.gain_options = {'1': 0x0, '2': 0x1, '4': 0x2, '8': 0x3,
                             '16': 0x4, '32': 0x5, '64': 0x6, '128': 0x7}
        self.gain = config.getchoice('gain', self.gain_options, default='128')
        # Sample rate
        self.sps_normal = {'20': 20, '45': 45, '90': 90, '175': 175,
                           '330': 330, '600': 600, '1000': 1000}
        self.sps_turbo = {'40': 40, '90': 90, '180': 180, '350': 350,
                          '660': 660, '1200': 1200, '2000': 2000}
        self.sps_options = self.sps_normal.copy()
        self.sps_options.update(self.sps_turbo)
        self.sps = config.getchoice('sample_rate', self.sps_options,
                                    default='660')
        self.is_turbo = str(self.sps) in self.sps_turbo
        # Input multiplexer: AINP and AINN
        mux_options = {'AIN0_AIN1': 0b0000, 'AIN0_AIN2': 0b0001,
                       'AIN0_AIN3': 0b0010, 'AIN1_AIN2': 0b0011,
                       'AIN1_AIN3': 0b0100, 'AIN2_AIN3': 0b0101,
                       'AIN1_AIN0': 0b0110, 'AIN3_AIN2': 0b0111,
                       'AIN0_AVSS': 0b1000, 'AIN1_AVSS': 0b1001,
                       'AIN2_AVSS': 0b1010, 'AIN3_AVSS': 0b1011,
                       'AVDD_AVSS_4': 0b1100, 'AVDD_AVSS_2': 0b1101,
                       'AVDD_AVSS': 0b1110}
        self.mux = config.getchoice('input_mux', mux_options,
                                    default='AIN0_AIN1')
        # PGA Bypass: only valid for gains 1, 2 and 4
        pga_bypass = config.getboolean('pga_bypass', default=False)
        if self.gain >= 0b011:
            pga_bypass = False
        self.pga_bypass = pga_bypass
        # Voltage Reference (CONFIG1 bits [2:1], TI SBAS751B Table 20 p.43)
        self.vref_options = {'internal': 0b00, 'external': 0b01,
                             'external_0': 0b01, 'avdd': 0b10}
        self.vref = config.getchoice('vref', self.vref_options,
                                     default='internal')
        # Burnout current sources (CONFIG2 bit 3, TI SBAS751B Table 22 p.44)
        self.burnout_current_sources = config.getboolean(
            'burnout_current_sources', default=False)
        # Conversion mode: continuous (CM[3]=1) or single-shot (CM[3]=0)
        self.conversion_mode = config.getchoice(
            'conversion_mode', {'continuous': 1, 'single_shot': 0},
            default='continuous')
        # Conservative settle delay after the RESET command. The datasheet
        # (TI SBAS751B section 8.4.1.3, p.33) states that no delay is required
        # after the RESET command once the I2C START/STOP timing is met, but
        # bench testing (task 01a2922d) lost CONFIG1 writes without a wait.
        # Default 1 ms matches the Adafruit reference driver.
        self.reset_settle_us = config.getfloat(
            'reset_settle_us', 1000., minval=100., maxval=10000.) * 1e-6
        # Internal temperature sensor snapshots (opt-in)
        self.temperature_sensor = config.getboolean(
            'temperature_sensor', default=False)
        self.temperature_sample_rate = config.getfloat(
            'temperature_sample_rate', 1., above=0.)
        self.temperature_conversions = config.getint(
            'temperature_conversions', 5, minval=1)
        # IDAC current
        self.idac_current_options = {'none': 0b000, '10': 0b001,
                                     '50': 0b010, '100': 0b011,
                                     '250': 0b100, '500': 0b101,
                                     '1000': 0b110, '1500': 0b111}
        self.idac_current = config.getchoice('idac_current',
                                             self.idac_current_options,
                                             default='none')
        # IDAC routing (REFP0/REFN0 are aliases for REFP/REFN)
        idac_pin_options = {'none': 0b000, 'AIN0': 0b001, 'AIN1': 0b010,
                            'AIN2': 0b011, 'AIN3': 0b100, 'REFP': 0b101,
                            'REFN': 0b110, 'REFP0': 0b101,
                            'REFN0': 0b110}
        self.idac_1_pin = config.getchoice('idac_1_pin', idac_pin_options,
                                           default='none')
        self.idac_2_pin = config.getchoice('idac_2_pin', idac_pin_options,
                                           default='none')
        # I2C Setup
        self.i2c = bus.MCU_I2C_from_config(config, default_addr=0x40,
                                           default_speed=100000)
        address = self.i2c.get_i2c_address()
        if address < 0x40 or address > 0x4F:
            raise config.error(
                "ADS122C04 config error: i2c_address 0x%x is out of range"
                " (valid range is 0x40-0x4F)" % (address,))
        self.mcu = mcu = self.i2c.get_mcu()
        self.oid = mcu.create_oid()
        # Data Ready (DRDY) Pin
        self.drdy_sync_mode = config.getchoice('drdy_sync', {
            'gpio': 0, 'register': 1}, default='gpio')
        if self.drdy_sync_mode == 0:
            # GPIO mode — require a physical data_ready_pin
            drdy_pin = config.get('data_ready_pin')
            ppins = printer.lookup_object('pins')
            drdy_ppin = ppins.lookup_pin(drdy_pin)
            self.data_ready_pin = drdy_ppin['pin']
            drdy_pin_mcu = drdy_ppin['chip']
            if drdy_pin_mcu != self.mcu:
                raise config.error(
                    "ADS122C04 config error: I2C communication and"
                    " data_ready_pin must be on the same MCU")
        else:
            # Register-poll mode — data_ready_pin is optional (ignored)
            drdy_pin = config.get('data_ready_pin', default=None)
            self.data_ready_pin = None
            if drdy_pin is not None:
                logging.info(
                    "ADS122C04 '%s' data_ready_pin specified in register-mode:"
                    " pin will be ignored", self.name)
        # Clock tracking
        chip_smooth = self.sps * UPDATE_INTERVAL * 2
        # Measurement conversion
        self.ffreader = bulk_sensor.FixedFreqReader(mcu, chip_smooth, "<i")
        # Process messages in batches
        self.batch_bulk = bulk_sensor.BatchBulkHelper(
            self.printer, self._process_batch, self._start_measurements,
            self._finish_measurements, UPDATE_INTERVAL)
        # Command Configuration
        mcu.add_config_cmd(
            "config_ads122c04 oid=%d i2c_oid=%d data_ready_pin=%s"
            " single_shot=%d drdy_mode=%d"
            % (self.oid, self.i2c.get_oid(),
               str(self.data_ready_pin) if self.data_ready_pin
               else "none",
               int(not self.conversion_mode),
               self.drdy_sync_mode))
        mcu.add_config_cmd("query_ads122c04 oid=%d rest_ticks=0"
                           % (self.oid,), on_restart=True)
        mcu.register_config_callback(self._build_config)
        self.query_ads122c04_cmd = None
        # Register values for the ADS122C04 configuration registers
        # (TI datasheet SBAS751B: Table 19 p.42, Table 20 p.43,
        #  Table 22 p.44, Table 23 p.45)
        # Register 0: MUX[7:4] | GAIN[3:1] | PGA_BYPASS[0]
        reg0 = ((self.mux << 4) | (self.gain << 1)
                | int(self.pga_bypass))
        # Register 1: DR[7:5] | MODE[4] | CM[3] | VREF[2:1] | TS[0]
        sps_list = self.sps_normal
        if self.is_turbo:
            sps_list = self.sps_turbo
        data_rate = list(sps_list.keys()).index(str(self.sps))
        reg1 = ((data_rate << 5) | (int(self.is_turbo) << 4)
                | (self.conversion_mode << 3)
                | (self.vref << 1))
        # Register 2: DRDY[7] | DCNT[6] | CRC[5:4] | BCS[3] | IDAC[2:0]
        #   DRDY bit 7 is a read-only conversion-ready flag; writes keep it
        #   at 0 (the nDRDY pin is always driven by the chip). DCNT and CRC
        #   default to 0 (disabled). BCS moved here from CONFIG1 bit 1.
        reg2 = (int(self.burnout_current_sources) << 3) | self.idac_current
        # Register 3: I1MUX[7:5] | I2MUX[4:2] | reserved[1:0]
        reg3 = (self.idac_1_pin << 5) | (self.idac_2_pin << 2)
        self.reg_values = [reg0, reg1, reg2, reg3]
        # Internal temperature sensor state
        self.reactor = self.printer.get_reactor()
        self._temperature_timer = None
        self._temperature_snapshot_active = False
        self._pending_samples = []
        self.last_temperature = None
        self.temperature_error_count = 0

    def setup_trigger_analog(self, trigger_analog_oid):
        self.mcu.add_config_cmd(
            "ads122c04_attach_trigger_analog oid=%d trigger_analog_oid=%d"
            % (self.oid, trigger_analog_oid), is_init=True)

    def _build_config(self):
        cmdqueue = self.i2c.get_command_queue()
        self.query_ads122c04_cmd = self.mcu.lookup_command(
            "query_ads122c04 oid=%c rest_ticks=%u", cq=cmdqueue)
        self.ffreader.setup_query_command("query_ads122c04_status oid=%c",
                                          oid=self.oid, cq=cmdqueue)
        errors = self.mcu.get_enumerations().get("ads122c04_error:", {})
        self._sensor_errors = {v: k for k, v in errors.items()}

    def get_mcu(self):
        return self.mcu

    def get_samples_per_second(self):
        return self.sps

    def get_status(self, eventtime):
        return {
            'errors': self.last_error_count,
            'overflows': self.ffreader.get_last_overflows(),
            'sample_rate': self.get_samples_per_second(),
            'temperature': self.last_temperature,
            'temperature_errors': self.temperature_error_count,
        }

    def lookup_sensor_error(self, error_code):
        return self._sensor_errors.get(
            error_code, "Unknown ads122c04 error %s" % (error_code,))

    # Returns a tuple of the minimum and maximum value of the sensor, used to
    # detect if a data value is saturated
    def get_range(self):
        return -0x800000, 0x7FFFFF

    # add_client interface, direct pass through to bulk_sensor API
    def add_client(self, callback):
        self.batch_bulk.add_client(callback)

    # Measurement decoding
    def _convert_samples(self, samples):
        adc_factor = 1. / (1 << 23)
        count = 0
        for ptime, val in samples:
            top_byte = (val >> 24) & 0xFF
            if top_byte != 0x00 and top_byte != 0xFF:
                self.last_error_count += 1
                logging.error("'%s' sample error: %s"
                              % (self.name,
                                 self.lookup_sensor_error(top_byte)))
                continue
            samples[count] = (round(ptime, 6), val,
                              round(val * adc_factor, 9))
            count += 1
        del samples[count:]

    # Start, stop, and process message batches
    def _start_measurements(self):
        self.last_error_count = 0
        self.consecutive_fails = 0
        self.reset()
        self._setup_chip()
        self.start_conversions()
        # Start bulk reading
        rest_ticks = self.mcu.seconds_to_clock(1. / (10. * self.sps))
        self.query_ads122c04_cmd.send([self.oid, rest_ticks])
        logging.info("ADS122C04 starting '%s' measurements", self.name)
        # Initialize clock tracking
        self.ffreader.note_start()
        self._pending_samples = []
        self._start_temperature_timer()

    def _finish_measurements(self):
        self._stop_temperature_timer()
        # don't use serial connection after shutdown
        if self.printer.is_shutdown():
            return
        # Halt bulk reading
        self.query_ads122c04_cmd.send_wait_ack([self.oid, 0])
        self.ffreader.note_end()
        # Put the ADC into power-down mode
        self._send_command(POWERDOWN_CMD)
        logging.info("ADS122C04 finished '%s' measurements", self.name)

    def _process_batch(self, eventtime):
        # Do not touch the bulk reader while a temperature snapshot has the
        # MCU sampling paused; the samples already received are kept in
        # self._pending_samples and merged into the next batch after resume.
        if self._temperature_snapshot_active:
            return None
        samples = self._pending_samples
        self._pending_samples = []
        samples.extend(self.ffreader.pull_samples())
        self._convert_samples(samples)
        return {'data': samples, 'errors': self.last_error_count,
                'overflows': self.ffreader.get_last_overflows()}

    # Internal temperature sensor support
    def _start_temperature_timer(self):
        if not self.temperature_sensor or self._temperature_timer is not None:
            return
        waketime = self.reactor.monotonic() + 1. / self.temperature_sample_rate
        self._temperature_timer = self.reactor.register_timer(
            self._temperature_event, waketime)

    def _stop_temperature_timer(self):
        if self._temperature_timer is not None:
            self.reactor.unregister_timer(self._temperature_timer)
            self._temperature_timer = None

    def _temperature_event(self, eventtime):
        if self.printer.is_shutdown() or self._temperature_timer is None:
            return self.reactor.NEVER
        if not self.mcu.is_fileoutput():
            try:
                self._snapshot_internal_temperature()
            except Exception:
                logging.exception(
                    "ADS122C04 '%s' internal temperature snapshot failed",
                    self.name)
                self.temperature_error_count += 1
        return self.reactor.monotonic() + 1. / self.temperature_sample_rate

    def _read_temperature_code(self):
        # RDATA (0x10) reads the 24-bit conversion word of the most recent
        # conversion; the temperature is the 14 MSBs (two's complement).
        params = self.i2c.i2c_read([RDATA_CMD], 3)
        if params is None:
            return None
        response = params.get('response')
        if response is None or len(response) < 3:
            return None
        raw = (((response[0] & 0xFF) << 16)
               | ((response[1] & 0xFF) << 8)
               | (response[2] & 0xFF))
        code = (raw >> TEMP_DATA_SHIFT) & TEMP_CODE_MASK
        if code & TEMP_SIGN_BIT:
            code -= TEMP_CODE_RANGE
        return code * TEMP_LSB_C

    def _snapshot_internal_temperature(self):
        # Pause the load cell bulk sampling on the MCU before touching the
        # ADC.  The FixedFreqReader session is re-synchronized on resume, so
        # the load cell stream is not corrupted.
        self._temperature_snapshot_active = True
        try:
            self.query_ads122c04_cmd.send_wait_ack([self.oid, 0])
            # Keep the load cell samples already received from the MCU
            self._pending_samples.extend(self.ffreader.pull_samples())
            # Read back the current register values
            regs = [self._read_reg(reg)
                    for reg in range(len(self.reg_values))]
            # Select temperature sensor mode: TS (bit 0) in register 1.
            # The datasheet states that with TS=1 the settings of register 0
            # have no effect and the internal reference is used; the MUX
            # change in register 0 is kept as requested.
            temp_reg0 = (TEMP_MUX << 4) | (regs[0] & 0x0F)
            temp_reg1 = regs[1] | TS_MASK
            self._write_reg(0, temp_reg0)
            self._write_reg(1, temp_reg1)
            conv_time = 1. / self.sps
            settle_time = max(TEMP_SETTLE_TIME, 2. * conv_time)
            if not self.conversion_mode:
                # Single-shot mode: writing a configuration register only
                # acts as START/SYNC while a conversion is ongoing.
                self.start_conversions()
            self.reactor.pause(self.reactor.monotonic() + settle_time)
            readings = []
            for i in range(self.temperature_conversions):
                if i:
                    if not self.conversion_mode:
                        self.start_conversions()
                    self.reactor.pause(self.reactor.monotonic() + conv_time)
                value = self._read_temperature_code()
                if value is not None:
                    readings.append(value)
            if readings:
                self.last_temperature = round(
                    sum(readings) / len(readings), 4)
            else:
                self.temperature_error_count += 1
                logging.error("ADS122C04 '%s' internal temperature read failed",
                              self.name)
        finally:
            try:
                self._restore_application_registers()
            finally:
                self._resume_bulk_readings()

    def _restore_application_registers(self):
        # Restore the configured register values (clears TS)
        for reg in range(len(self.reg_values)):
            self._write_reg(reg, self.reg_values[reg])
        if not self.conversion_mode:
            self.start_conversions()

    def _resume_bulk_readings(self):
        try:
            rest_ticks = self.mcu.seconds_to_clock(1. / (10. * self.sps))
            self.query_ads122c04_cmd.send([self.oid, rest_ticks])
            # Re-enabling the query command resets the MCU bulk sequence, so
            # re-initialize the fixed frequency clock tracker.
            self.ffreader.note_start()
        finally:
            self._temperature_snapshot_active = False

    def _send_command(self, cmd):
        self.i2c.i2c_write([cmd])

    def reset(self):
        self._send_command(RESET_CMD)
        # Conservative settle delay before the first WREG. The datasheet
        # (8.4.1.3) requires no delay after the RESET command; bench testing
        # (01a2922d) saw CONFIG1 writes dropped without it.
        time.sleep(self.reset_settle_us)

    def _read_reg_response(self, reg):
        cmd = [RREG_CMD_START | ((reg << RREG_SHIFT) & RREG_MASK)]
        return self.i2c.i2c_read(cmd, 1)

    def _read_reg(self, reg):
        params = self._read_reg_response(reg)
        if params is None:
            # fileoutput/batch mode has no response data
            return 0
        return params['response'][0]

    def _write_reg(self, reg, val):
        cmd = [WREG_CMD_START | ((reg << RREG_SHIFT) & WREG_MASK), val]
        self.i2c.i2c_write(cmd)

    def _setup_chip(self):
        # Write all four configuration registers
        for reg in range(len(self.reg_values)):
            self._write_reg(reg, self.reg_values[reg])
        # Read back and verify (mask the read-only DRDY bit in register 2)
        is_fileoutput = self.mcu.is_fileoutput()
        for reg in range(len(self.reg_values)):
            written = self.reg_values[reg]
            params = self._read_reg_response(reg)
            if is_fileoutput:
                continue
            if params is None or not params.get('response'):
                raise self.printer.command_error(
                    "ADS122C04 I2C read failed for register 0x%x - bus error"
                    " (no response from I2C address 0x%x)"
                    % (reg, self.i2c.get_i2c_address()))
            read_val = params['response'][0]
            # CONFIG2 bit 7 (DRDY) is a read-only flag; it is not written,
            # so mask it out (REG2_DRDY_MASK = 0x7F) before comparing.
            mask = REG2_DRDY_MASK if reg == 0x02 else 0xFF
            if (read_val & mask) != (written & mask):
                raise self.printer.command_error(
                    "ADS122C04 register 0x%x writeback mismatch: wrote 0x%02x,"
                    " read 0x%02x (I2C transport is working; the write was"
                    " ACKed but not applied - check reset_settle_us)"
                    % (reg, written & mask, read_val & mask))

    def start_conversions(self):
        self._send_command(START_SYNC_CMD)


ADS122C04_SENSOR_TYPES = {"ads122c04": ADS122C04}
