# ODrives of a Hangprinter on a CAN bus, and homing with their help
#
# Copyright (C) 2026       Contributors
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# Without this module G28 just declares that the nozzle is at the origin.
# With it, G28 tightens the lines in torque mode, finds the nozzle by means of
# the motor encoders, moves it to the origin and references the encoders there.
# The search itself is in chelper/hangprinter_homing.h.
import logging, math, socket, struct
import chelper

# ODrive's CANSimple protocol: message id = node id << 5 | command
GET_ENCODER_ESTIMATES = 0x09
SET_CONTROLLER_MODES = 0x0b
SET_INPUT_POS = 0x0c
SET_INPUT_TORQUE = 0x0e
TORQUE_CONTROL, POSITION_CONTROL, PASSTHROUGH = 1, 3, 1

REPLY_TIMEOUT = .010
LIFT_HEIGHT = 3.
TRAVEL_SPEED = 100.

HOMING_ERRORS = {
    1: "check the anchors, winch_mover_weight, winch_min_force and"
       " winch_max_force",
    2: "a line kept winding in. Is one broken or loose?",
    3: "the nozzle went much too far. Check winch_mover_weight and the motor"
       " directions",
    4: "the nozzle did not follow. Check winch_mover_weight and"
       " winch_min_force",
    5: "the line movements do not match the configured anchors,"
       " rotation_distance or motor directions",
    6: "the nozzle hit something above the bed near the origin",
}

# A real bus, by way of Linux SocketCAN
class CanBus:
    FRAME = struct.Struct('=IB3x8s')
    RTR_FLAG = 0x40000000
    def __init__(self, printer, interface):
        self.reactor = printer.get_reactor()
        self.sock = socket.socket(socket.PF_CAN, socket.SOCK_RAW,
                                  socket.CAN_RAW)
        self.sock.bind((interface,))
        self.sock.setblocking(False)
        self.missing, self.replies, self.completion = set(), {}, None
        self.fd_handle = self.reactor.register_fd(self.sock.fileno(),
                                                  self._handle_frame)
    def close(self):
        self.reactor.unregister_fd(self.fd_handle)
        self.sock.close()
    def _handle_frame(self, eventtime):
        try:
            frame = self.sock.recv(self.FRAME.size)
        except OSError:
            return
        can_id, size, data = self.FRAME.unpack(frame)
        if can_id in self.missing:
            self.replies[can_id] = data[:size]
            self.missing.discard(can_id)
            if not self.missing:
                self.completion.complete(None)
    def send(self, can_id, data):
        self.sock.send(self.FRAME.pack(can_id, len(data), data))
    def request(self, can_ids):
        self.missing, self.replies = set(can_ids), {}
        self.completion = self.reactor.completion()
        for can_id in can_ids:
            self.sock.send(self.FRAME.pack(can_id | self.RTR_FLAG, 8, b''))
        self.completion.wait(self.reactor.monotonic() + REPLY_TIMEOUT)
        self.missing = set()
        return self.replies

# Simulated drives in batch mode. They understand the same frames, but have no
# step and direction wires, so the steps are sent as well. For the other end see
# hp-sim5's integrations/shared/driveLink.mjs
class SimulationLink:
    TICKS_PER_SECOND = 750000
    SAMPLE_TIME = .002
    def __init__(self, printer, path, drives):
        self.printer, self.drives = printer, drives
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(path)
        self.reader = self.sock.makefile('r')
        self.toolhead = printer.lookup_object('toolhead')
        self.sent_time = self.generated_time = 0.
        self.sent_turns = [0.] * len(drives)
        motion_queuing = printer.lookup_object('motion_queuing')
        motion_queuing.register_flush_callback(self._handle_flush)
    def close(self):
        # Steps are only generated right after the flush callback
        self._send_steps(self.generated_time)
        self.sock.close()
    def _handle_flush(self, flush_time, step_gen_time):
        self._send_steps(self.generated_time)
        self.generated_time = step_gen_time
    def _send_steps(self, until):
        lines = []
        while self.sent_time + self.SAMPLE_TIME <= until:
            self.sent_time += self.SAMPLE_TIME
            ticks = int(self.sent_time * self.TICKS_PER_SECOND)
            for i, drive in enumerate(self.drives):
                turns = drive.step_turns(self.sent_time)
                if turns != self.sent_turns[i]:
                    lines.append('S %d %d %.9f\n' % (
                        ticks, drive.address, turns - self.sent_turns[i]))
                    self.sent_turns[i] = turns
        self.sock.sendall(''.join(lines).encode())
    def _exchange(self, line):
        now = self.toolhead.get_last_move_time()
        self.toolhead.flush_step_generation()
        self._send_steps(now)
        self.sock.sendall((line % int(now * self.TICKS_PER_SECOND)).encode())
        return self.reader.readline().strip()
    def send(self, can_id, data):
        self._exchange('F %%d %x %s\n' % (can_id, data.hex()))
    def request(self, can_ids):
        replies = {can_id: self._exchange('R %%d %x\n' % (can_id,))
                   for can_id in can_ids}
        return {can_id: bytes.fromhex(reply)
                for can_id, reply in replies.items() if reply != '-'}

class Drive:
    def __init__(self, stepper, address):
        self.stepper, self.address = stepper, address
        self.name = stepper.get_name()
        self.turn_distance, steps = stepper.get_rotation_distance()
        self.steps_per_turn = steps
        # The drive counts up where its motor turns forwards
        self.sign = -1. if stepper.get_dir_inverted()[0] else 1.
        self.reference = 0.
    def can_id(self, command):
        return self.address << 5 | command
    def step_turns(self, print_time):
        return (self.stepper.get_past_mcu_position(print_time)
                * self.sign / self.steps_per_turn)

class HangprinterDrives:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.interface = config.get('can_interface', None)
        self.simulation = config.get('simulation_link', None)
        if (self.interface is None) == (self.simulation is None):
            raise config.error(
                "hangprinter_drives needs can_interface or simulation_link")
        self.bus, self.drives = None, []
        self.printer.register_event_handler("klippy:connect",
                                            self._handle_connect)
        self.printer.register_event_handler("klippy:disconnect",
                                            self._handle_disconnect)
    def _handle_connect(self):
        self.toolhead = self.printer.lookup_object('toolhead')
        kin = self.toolhead.get_kinematics()
        descriptors = getattr(kin, 'm569_driver_descriptors', None)
        if not descriptors:
            raise self.printer.config_error(
                "hangprinter_drives needs kinematics: winch")
        for stepper, descriptor in zip(kin.get_steppers(), descriptors):
            address = descriptor['motor_address']
            if address is None:
                raise self.printer.config_error(
                    "hangprinter_drives needs m569_address in section %s"
                    % (stepper.get_name(),))
            self.drives.append(Drive(stepper, address['can_address']))
        try:
            if self.simulation is not None:
                self.bus = SimulationLink(self.printer, self.simulation,
                                          self.drives)
            else:
                self.bus = CanBus(self.printer, self.interface)
        except OSError as e:
            raise self.printer.config_error(
                "Unable to reach the motor drives: %s" % (e,))
        kin.homing_drives = self
    def _handle_disconnect(self):
        if self.bus is not None:
            self.bus.close()
            self.bus = None
    # Low level commands
    def read_encoders(self):
        ids = [drive.can_id(GET_ENCODER_ESTIMATES) for drive in self.drives]
        replies = self.bus.request(ids)
        turns = []
        for drive, can_id in zip(self.drives, ids):
            data = replies.get(can_id, b'')
            value = struct.unpack('<f', data[:4])[0] if len(data) >= 4 else None
            if value is None or not math.isfinite(value):
                raise self.printer.command_error(
                    "No encoder reading from ODrive %d (%s)"
                    % (drive.address, drive.name))
            turns.append(value * drive.sign)
        return turns
    def _set_mode(self, drive, mode):
        self.bus.send(drive.can_id(SET_CONTROLLER_MODES),
                      struct.pack('<II', mode, PASSTHROUGH))
    def _set_torque(self, drive, torque):
        self.bus.send(drive.can_id(SET_INPUT_TORQUE),
                      struct.pack('<f', torque * drive.sign))
    def _hold(self, turns):
        for drive, value in zip(self.drives, turns):
            self.bus.send(drive.can_id(SET_INPUT_POS),
                          struct.pack('<fhh', value * drive.sign, 0, 0))
            self._set_mode(drive, POSITION_CONTROL)
    def encoder_degrees(self):
        # How far each motor has turned since the last homing, by CAN address
        return {drive.address: (turns - drive.reference) * 360.
                for drive, turns in zip(self.drives, self.read_encoders())}
    # Homing
    def _search(self, ffi_lib, homing):
        # Returns the encoder readings at the place where the nozzle was found
        reactor = self.printer.get_reactor()
        batch = self.toolhead.mcu.is_fileoutput()
        tick_time = ffi_lib.winch_homing_tick_time()
        torque = chelper.get_ffi()[0].new('double[]', len(self.drives))
        next_tick = reactor.monotonic()
        in_torque_mode = False
        while 1:
            if batch:
                self.toolhead.dwell(tick_time)
            else:
                # Catch up on a late tick, but don't try to make up for a stall
                next_tick = max(next_tick + tick_time, reactor.monotonic())
                reactor.pause(next_tick)
            turns = self.read_encoders()
            status = ffi_lib.winch_homing_tick(homing, turns, torque)
            if status:
                break
            for i, drive in enumerate(self.drives):
                self._set_torque(drive, torque[i])
                if not in_torque_mode:
                    self._set_mode(drive, TORQUE_CONTROL)
            in_torque_mode = True
        if status != 1:
            error = ffi_lib.winch_homing_error(homing)
            raise self.printer.command_error(
                "Homing failed: %s" % (HOMING_ERRORS.get(error, "unknown"),))
        return turns
    def home(self, kin, homing_state):
        ffi_main, ffi_lib = chelper.get_ffi()
        toolhead, num = self.toolhead, len(self.drives)
        kin.stepper_enable.set_motors_enable([d.name for d in self.drives],
                                             True)
        toolhead.wait_moves()
        homing = ffi_lib.winch_homing_alloc(
            kin.flex_helper.get_ptr(), [d.turn_distance for d in self.drives])
        if homing == ffi_main.NULL:
            raise self.printer.command_error(
                "Homing with motor encoders needs 4 to 8 lines")
        homing = ffi_main.gc(homing, ffi_lib.winch_homing_free)
        start_time = toolhead.get_last_move_time()
        try:
            turns = self._search(ffi_lib, homing)
        except self.printer.command_error:
            self._stop()
            raise
        pos = ffi_main.new('double[3]')
        expected_error = ffi_main.new('double[1]')
        extra_turns = ffi_main.new('double[]', num)
        ffi_lib.winch_homing_finish(homing, pos, expected_error, extra_turns)
        self._hold([t + e for t, e in zip(turns, extra_turns)])
        duration = toolhead.get_last_move_time() - start_time
        self.printer.lookup_object('gcode').respond_info(
            "Found the nozzle at X%.1f Y%.1f Z%.1f after %.1f s,"
            " to about %.1f mm" % (*pos, duration, expected_error[0]))
        # Now the usual motion planning can take over
        kin.forget_transition()
        homing_state.set_axes([0, 1, 2])
        toolhead.set_position([*pos] + toolhead.get_position()[3:], 'xyz')
        toolhead.manual_move([None, None, max(pos[2], 0.) + LIFT_HEIGHT],
                             TRAVEL_SPEED)
        toolhead.manual_move([0., 0., 0.], TRAVEL_SPEED)
        toolhead.wait_moves()
        for drive, value in zip(self.drives, self.read_encoders()):
            drive.reference = value
    def _stop(self):
        # Hold the motors where they are, if the drives still answer
        try:
            self._hold(self.read_encoders())
        except (OSError, self.printer.command_error):
            logging.exception("Unable to stop the motors after homing")

def load_config(config):
    return HangprinterDrives(config)
