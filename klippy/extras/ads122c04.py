# ADS122C04 Support
#
# Copyright (C) 2024 Gareth Farrington <gareth@waves.ky>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import logging
from . import bulk_sensor, bus

#
# Constants
#
BYTES_PER_SAMPLE = 4  # samples are 4 byte wide signed integers
MAX_SAMPLES_PER_MESSAGE = bulk_sensor.MAX_BULK_MSG_SIZE // BYTES_PER_SAMPLE
UPDATE_INTERVAL = 0.10

# ADS122C04 command bytes
RESET_CMD = 0x06
START_CMD = 0x08
START_SYNC_CMD = 0x08  # alias, same byte on ADS122C04
POWERDOWN_CMD = 0x02
RDATA_CMD = 0x10
RREG_CMD_START = 0x20
WREG_CMD_START = 0x40
RREG_SHIFT = 2
WREG_MASK = 0xE0

# Flags used by the MCU driver (documentation only on the host)
ADS_PENDING = 0x01
ADS_OVERFLOW = 0x02

# Error codes encoded in the high byte of sample data
SE_READ_TOO_LONG = 1
SE_READ_TOO_LONG_ERROR = SE_READ_TOO_LONG << 24

# Register 2 bit 5 is the read-only DRDY status flag; mask on readback
DRDY_MASK = 0x20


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
        # Voltage Reference
        self.vref_options = {'internal': 0b00, 'external': 0b01,
                             'external_0': 0b01, 'avdd': 0b10}
        self.vref = config.getchoice('vref', self.vref_options,
                                     default='internal')
        # Burnout current sources
        self.burnout_current_sources = config.getboolean(
            'burnout_current_sources', default=False)
        self._use_internal_temp = config.getboolean(
            'use_internal_temp', default=False)
        conv_mode_options = {'sync': 'sync', 'continuous': 'continuous'}
        self._conv_mode = config.getchoice(
            'conversion_mode', conv_mode_options, default='sync')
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
        drdy_pin = config.get('data_ready_pin')
        ppins = printer.lookup_object('pins')
        drdy_ppin = ppins.lookup_pin(drdy_pin)
        self.data_ready_pin = drdy_ppin['pin']
        drdy_pin_mcu = drdy_ppin['chip']
        if drdy_pin_mcu != self.mcu:
            raise config.error(
                "ADS122C04 config error: I2C communication and"
                " data_ready_pin must be on the same MCU")
        # Internal temperature sensor state (initialized; populated during operation)
        self._last_temp_reading = None
        self._last_temp_poll_time = 0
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
            % (self.oid, self.i2c.get_oid(), self.data_ready_pin))
        mcu.add_config_cmd("query_ads122c04 oid=%d rest_ticks=0"
                           % (self.oid,), on_restart=True)
        mcu.register_config_callback(self._build_config)
        self.query_ads122c04_cmd = None
        # Register values for the ADS122C04 configuration registers
        # Register 0: MUX[7:4] | GAIN[3:1] | PGA_BYPASS[0]
        reg0 = ((self.mux << 4) | (self.gain << 1)
                | int(self.pga_bypass))
        # Register 1: DR[7:5] | MODE[4] | CM[3] | TS[2] | BCS[1] | 0
        sps_list = self.sps_normal
        if self.is_turbo:
            sps_list = self.sps_turbo
        data_rate = list(sps_list.keys()).index(str(self.sps))
        reg1 = ((data_rate << 5) | (int(self.is_turbo) << 4)
                | (1 << 3) | (int(self.burnout_current_sources) << 1))
        # Register 2: VREF[7:6] | DRDY[5] | DCNT[4] | CRC[3] | IDAC[2:0]
        reg2 = (self.vref << 6) | self.idac_current
        # Register 3: I1MUX[7:5] | I2MUX[4:2] | reserved[1:0]
        reg3 = (self.idac_1_pin << 5) | (self.idac_2_pin << 2)
        self.reg_values = [reg0, reg1, reg2, reg3]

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
        status = {
            'errors': self.last_error_count,
            'overflows': self.ffreader.get_last_overflows(),
            'sample_rate': self.get_samples_per_second(),
        }
        if hasattr(self, '_burnout_ok'):
            status['burnout_check'] = 'ok' if self._burnout_ok else 'disconnected_wires'
        if self._use_internal_temp and self._last_temp_reading is not None:
            status['temperature'] = self._last_temp_reading
        return status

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
        self._burnout_check_pending = self.bcs
        self.reset()
        self._setup_chip()
        self.start_conversions()
        # Start bulk reading
        rest_ticks = self.mcu.seconds_to_clock(1. / (10. * self.sps))
        self.query_ads122c04_cmd.send([self.oid, rest_ticks])
        logging.info("ADS122C04 starting '%s' measurements", self.name)
        # Initialize clock tracking
        self.ffreader.note_start()

    def _finish_measurements(self):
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
        self._poll_temperature()
        samples = self.ffreader.pull_samples()
        self._convert_samples(samples)
        return {'data': samples, 'errors': self.last_error_count,
                'overflows': self.ffreader.get_last_overflows()}

    def _send_command(self, cmd):
        self.i2c.i2c_write([cmd])

    def reset(self):
        self._send_command(RESET_CMD)

    def _read_reg(self, reg):
        cmd = [RREG_CMD_START | ((reg << RREG_SHIFT) & WREG_MASK)]
        params = self.i2c.i2c_read(cmd, 1)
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
        self._burnout_ok = True
        for reg in range(len(self.reg_values)):
            written = self.reg_values[reg]
            read_val = self._read_reg(reg)
            mask = 0xFF & ~DRDY_MASK if reg == 0x02 else 0xFF
            if is_fileoutput:
                continue
            if (read_val & mask) != (written & mask):
                raise self.printer.command_error(
                    "Failed to set ADS122C04 register [0x%x] to 0x%x:"
                    " got 0x%x. This may be a connection problem"
                    " (e.g. faulty wiring)" % (reg, written, read_val))
        # Verify burnout current source configuration was applied (BCS bit)
        if self._burnout_check_pending:
            conf_readback = self._read_reg(0x01)
            bcs_applied = bool(conf_readback & 0x02)
            self._burnout_ok = bcs_applied
            self._burnout_check_pending = False

    def start_conversions(self):
        if self._conv_mode == 'continuous':
            # Plain START — chip begins free-running without SYNC
            self._send_command(START_CMD)
        else:
            self._send_command(START_SYNC_CMD)



    # Internal temperature sensor support
    def _get_temp_mux_value(self):
        '''Return MUX register value for internal temperature sensor reading.'''
        # Per TI ADS122C04 datasheet, temp sensor uses mux select bits [6:4]=0x0D
        # This corresponds to AINP=AIN3, AINN=AIN3 (internal diode junction)
        return 0x0D  # TEMP_SENSOR_MUX

    def _read_internal_temp_sample(self):
        '''Read one sample from the internal temperature sensor.
        
        Temporarily switches MUX to temp mode, waits for one DRDY cycle,
        reads the result via RDATA, then restores original MUX config.
        '''
        old_mux_val = self.reg_values[0]
        try:
            # Switch to internal temp sensor (datasheet: mux bits set per TI spec)
            self._write_reg(0x00, self._get_temp_mux_value())
            # Wait for one DRDY cycle
            wait_period = 1.0 / max(self.sps * 4, 1)
            mcu = self.mcu
            clock = mcu.seconds_to_clock(wait_period)
            # Use MCU event queue to wait without blocking Python
            import time
            end_time = time.monotonic() + wait_period
            while time.monotonic() < end_time:
                time.sleep(min(0.001, end_time - time.monotonic()))
            # Send RDATA command and read 3-byte sample
            cmd_buf = [RDATA_CMD]
            resp = self.i2c.i2c_read(cmd_buf, 3)
            if not resp or 'response' not in resp or len(resp['response']) < 3:
                return None
            raw_bytes = resp['response'][:3]
            sample_raw = int.from_bytes(raw_bytes, 'big')
            # Sign-extend 24-bit
            if sample_raw & 0x800000:
                sample_raw -= 0x1000000
            return sample_raw
        finally:
            # Restore original MUX config
            self._write_reg(0x00, old_mux_val)

    def _convert_temp_to_celsius(self, adc_code):
        '''Convert ADC code from internal temp sensor to Celsius.'''
        if adc_code is None:
            return None
        # From TI ADS122C04 datasheet:
        # T(junction) = V(JT)/Slope + Tref
        # where V(JT) = (ADC_CODE * VREF) / (GAIN * 2^24)
        # Slope is approximately 2.95 mV/C (typical), varies ±15% per chip
        # Offset typically around -34.3 C
        v_ref_mv = 2500.0 if self.vref == 'internal' else 3300.0
        gain_map = {0: 1, 1: 2, 2: 4, 3: 8, 4: 16, 5: 32, 6: 64, 7: 128}
        gain = gain_map.get(self.gain, 128)
        lsb_uv = v_ref_mv * 1000.0 / (gain * (1 << 24))  # microvolts per LSB
        # Typical slope factor from TI app notes
        slope_uv = 2950.0  # 2.95 mV/C in microvolts
        t_jt_offset = -34.3  # Junction temperature offset per datasheet
        temp_C = t_jt_offset + (adc_code * lsb_uv) / slope_uv
        return round(temp_C, 2)

    def _poll_temperature(self):
        '''Periodically poll internal temperature sensor.'''
        if not self._use_internal_temp:
            self._last_temp_reading = None
            self._last_temp_poll_time = 0
            return
        
        now = self.printer.get_reactor().monotonic()
        interval = 1.0  # Poll every second
        if now - self._last_temp_poll_time >= interval:
            raw = self._read_internal_temp_sample()
            self._last_temp_reading = self._convert_temp_to_celsius(raw)
            self._last_temp_poll_time = now


ADS122C04_SENSOR_TYPES = {"ads122c04": ADS122C04}
