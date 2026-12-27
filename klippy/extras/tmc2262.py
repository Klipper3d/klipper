# TMC2262 configuration
#
# Copyright (C) 2026  Rogerio Goncalves <rogerlz@gmail.com>
# Copyright (C) 2026  Uriah Kessman <fishyfabspnw@gmail.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from . import tmc, tmc2130, tmc5262

Fields = dict(tmc5262.Fields)
# The TMC2262 has dedicated STEP/DIR inputs.
Fields["GCONF"] = {
    "fast_standstill":       0x01 << 0,
    "en_pwm_mode":           0x01 << 1,
    "multistep_filt":        0x01 << 2,
    "shaft":                 0x01 << 3,
    "small_hysteresis":      0x01 << 4,
    "stop_enable":           0x01 << 5,
    "direct_mode":           0x01 << 6,
    "ov_nn":                 0x01 << 12
}
Fields["DO_CONF"] = {
    "do0_error":             0x01 << 0,
    "do0_otpw":              0x01 << 1,
    "do0_stall":             0x01 << 2,
    "do0_index":             0x01 << 3,
    "do0_ov":                0x01 << 7,
    "do0_udcstep":           0x01 << 8,
    "do0_ev_n_deviation":    0x01 << 12,
    "do1_error":             0x01 << 13,
    "do1_otpw":              0x01 << 14,
    "do1_stall":             0x01 << 15,
    "do1_index":             0x01 << 16,
    "do1_ov":                0x01 << 20,
    "do1_udcstep":           0x01 << 21,
    "do1_ev_n_deviation":    0x01 << 25,
    "do0_npp_pp":            0x01 << 28,
    "do0_invpp":             0x01 << 29,
    "do1_npp_pp":            0x01 << 30,
    "do1_invpp":             0x01 << 31
}
Fields["IOIN"] = {
    "step":                  0x01 << 0,
    "dir":                   0x01 << 1,
    "encb":                  0x01 << 2,
    "enca":                  0x01 << 3,
    "drv_enn":               0x01 << 4,
    "encn":                  0x01 << 5,
    "ext_res_det":           0x01 << 13,
    "ext_clk":               0x01 << 14,
    "silicon_rv":            0x07 << 16
}
Fields["DRV_STATUS"] = {
    "sg_result":             0x3ff << 0,
    "s2vsa":                 0x01 << 12,
    "s2vsb":                 0x01 << 13,
    "stealth":               0x01 << 14,
    "cs_actual":             0xff << 16,
    "stallguard":            0x01 << 24,
    "ot":                    0x01 << 25,
    "s2ga":                  0x01 << 27,
    "s2gb":                  0x01 << 28,
    "ola":                   0x01 << 29,
    "olb":                   0x01 << 30
}
Fields["PWMCONF"] = {
    "sd_on_meas_lo":         0x0f << 12,
    "sd_on_meas_hi":         0x0f << 16
}


######################################################################
# TMC2262 printer object
######################################################################

class TMC2262:
    def __init__(self, config):
        # Setup mcu communication
        self.fields = tmc.FieldHelper(Fields, tmc5262.SignedFields,
                                      tmc5262.FieldFormatters)
        self.mcu_tmc = tmc2130.MCU_TMC_SPI(config, tmc5262.Registers,
                                           self.fields, tmc5262.TMC_FREQUENCY)
        # Register commands
        cmdhelper = tmc5262.TMC5262CommandHelper(config, self.mcu_tmc)
        cmdhelper.setup_register_dump(tmc5262.ReadRegisters)
        self.get_phase_offset = cmdhelper.get_phase_offset
        self.clear_mcu_phase_offset = cmdhelper.clear_mcu_phase_offset
        self.get_status = cmdhelper.get_status

def load_config_prefix(config):
    return TMC2262(config)
