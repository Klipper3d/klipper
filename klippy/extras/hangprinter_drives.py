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
import errno, logging, math, socket, struct
import chelper, stepper as stepper_module

# ODrive's CANSimple protocol: message id = node id << 5 | command
GET_ENCODER_ESTIMATES = 0x09
SET_CONTROLLER_MODES = 0x0b
SET_INPUT_POS = 0x0c
SET_INPUT_TORQUE = 0x0e
TORQUE_CONTROL, POSITION_CONTROL, PASSTHROUGH = 1, 3, 1

REPLY_TIMEOUT = .010
SEND_RETRY_TIME, SEND_RETRIES = .001, 10
HOLD_TIME = .020
MAX_SLIP = .05 # motor turns. More means that a motor does not hold its position
LIFT_HEIGHT = 3.
TRAVEL_SPEED = 100.
TUNING_SPEED = 600. # mm/s, or max_velocity if that is lower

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
    7: "the host was too busy to watch the motors",
}

# A real bus, by way of Linux SocketCAN
class CanBus:
    FRAME = struct.Struct('=IB3x8s')
    RTR_FLAG = 0x40000000
    def __init__(self, printer, interface):
        self.printer = printer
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
        if can_id in self.missing and size == 8:
            self.replies[can_id] = data
            self.missing.discard(can_id)
            if not self.missing:
                self.completion.complete(None)
    def _send_frame(self, can_id, size, data, pulls=False):
        for retries_left in reversed(range(SEND_RETRIES)):
            if pulls and self.printer.is_shutdown():
                raise self.printer.command_error("Homing was interrupted")
            try:
                self.sock.send(self.FRAME.pack(can_id, size, data))
                return
            except OSError as e:
                # The transmit queue may just be full for the moment
                if e.errno not in (errno.ENOBUFS, errno.EAGAIN) \
                   or not retries_left:
                    raise self.printer.command_error(
                        "Unable to send to the motor drives: %s" % (e,))
            self.reactor.pause(self.reactor.monotonic() + SEND_RETRY_TIME)
    # A frame that makes a motor pull is not sent any more after a shutdown
    def send(self, can_id, data, pulls=False):
        self._send_frame(can_id, len(data), data, pulls)
    def request(self, can_ids):
        # An answer that is here already is an old one
        try:
            while 1:
                self.sock.recv(self.FRAME.size)
        except OSError:
            pass
        self.missing, self.replies = set(can_ids), {}
        self.completion = self.reactor.completion()
        for can_id in can_ids:
            self._send_frame(can_id | self.RTR_FLAG, 8, b'')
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
    def send(self, can_id, data, pulls=False):
        if self._exchange('F %%d %x %s\n' % (can_id, data.hex())):
            raise self.printer.command_error(
                "Unable to send to the motor drives")
    def request(self, can_ids):
        replies = {can_id: self._exchange('R %%d %x\n' % (can_id,))
                   for can_id in can_ids}
        return {can_id: bytes.fromhex(reply)
                for can_id, reply in replies.items() if reply != '-'}

class Drive:
    def __init__(self, stepper, address, gearing=1.):
        self.stepper, self.address = stepper, address
        self.name = stepper.get_name()
        # The encoder is on the motor, before any gears
        rotation_distance, steps_per_rotation = stepper.get_rotation_distance()
        self.turn_distance = rotation_distance / gearing
        self.steps_per_turn = steps_per_rotation / gearing
        # The drive counts up where its motor turns forwards
        self.sign = -1. if stepper.get_dir_inverted()[0] else 1.
        self.reference = self.turns = 0.
    def can_id(self, command):
        return self.address << 5 | command
    def step_turns(self, print_time):
        return (self.stepper.get_past_mcu_position(print_time)
                * self.sign / self.steps_per_turn)

class HangprinterDrives:
    def __init__(self, config):
        self.printer, self.config = config.get_printer(), config
        self.interface = config.get('can_interface', None)
        self.simulation = config.get('simulation_link', None)
        if (self.interface is None) == (self.simulation is None):
            raise config.error(
                "hangprinter_drives needs can_interface or simulation_link")
        # With spool history compensation on, homing records how tight it
        # winds each line. Lifting the nozzle this high afterwards lets the
        # lower lines out further, so that more of them is known.
        self.tuning_height = config.getfloat('strain_tuning_height', 0.,
                                             minval=0.)
        self.bus, self.drives = None, []
        self.in_torque_mode = False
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
        if self.printer.lookup_object('safe_z_home', None) is not None:
            raise self.printer.config_error(
                "hangprinter_drives homes all axes at once, so it does not work"
                " with safe_z_home")
        stepper_enable = self.printer.lookup_object('stepper_enable')
        for stepper, descriptor in zip(kin.get_steppers(), descriptors):
            address = descriptor['motor_address']
            if address is None:
                raise self.printer.config_error(
                    "hangprinter_drives needs m569_address in section %s"
                    % (stepper.get_name(),))
            address = address['can_address']
            # CANSimple has six bits for the address, and 63 means all drives
            if (not 0 <= address <= 62
                or address in [drive.address for drive in self.drives]):
                raise self.printer.config_error(
                    "m569_address in section %s must be the CAN address of its"
                    " own ODrive, up to 62" % (stepper.get_name(),))
            gearing = stepper_module.parse_gear_ratio(
                self.config.getsection(stepper.get_name()), True)
            self.drives.append(Drive(stepper, address, gearing))
            # A single loose line is enough to move the nozzle
            stepper_enable.lookup_enable(
                stepper.get_name()).register_state_callback(
                    lambda print_time, enabled:
                    enabled or kin.clear_homing_state('xyz'))
        try:
            if self.simulation is not None:
                self.bus = SimulationLink(self.printer, self.simulation,
                                          self.drives)
            else:
                self.bus = CanBus(self.printer, self.interface)
        except OSError as e:
            raise self.printer.config_error(
                "Unable to reach the motor drives: %s" % (e,))
        kin.use_homing_drives(self)
    def _handle_disconnect(self):
        if self.bus is not None:
            if self.in_torque_mode:
                self._hold_all()
            self.bus.close()
            self.bus = None
    # Low level commands
    def read_encoders(self):
        ids = [drive.can_id(GET_ENCODER_ESTIMATES) for drive in self.drives]
        replies = self.bus.request(ids)
        silent = None
        for drive, can_id in zip(self.drives, ids):
            data = replies.get(can_id, b'')
            value = struct.unpack('<f', data[:4])[0] if data else math.nan
            if math.isfinite(value):
                drive.turns = value * drive.sign
            else:
                silent = silent or drive
        if silent is not None:
            raise self.printer.command_error(
                "No encoder reading from ODrive %d (%s)"
                % (silent.address, silent.name))
        return [drive.turns for drive in self.drives]
    def _check_running(self):
        if self.printer.is_shutdown():
            raise self.printer.command_error("Homing was interrupted")
    def _set_mode(self, drive, mode):
        self.bus.send(drive.can_id(SET_CONTROLLER_MODES),
                      struct.pack('<II', mode, PASSTHROUGH),
                      pulls=mode == TORQUE_CONTROL)
    def _set_torque(self, drive, torque):
        self.bus.send(drive.can_id(SET_INPUT_TORQUE),
                      struct.pack('<f', torque * drive.sign), pulls=True)
    def _hold_at(self, drive, turns):
        # Say everything twice, because a message can get lost: a drive that
        # misses its position jumps to an old one when the mode changes, and one
        # that misses the mode goes on pulling
        for i in range(2):
            self.bus.send(drive.can_id(SET_INPUT_POS),
                          struct.pack('<fhh', turns * drive.sign, 0, 0))
        for i in range(2):
            self._set_mode(drive, POSITION_CONTROL)
    def encoder_degrees(self):
        # How far each motor has turned since the last homing, by CAN address
        return {drive.address: (turns - drive.reference) * 360.
                for drive, turns in zip(self.drives, self.read_encoders())}
    # Homing
    def _search(self, ffi_lib, homing):
        # Returns the encoder readings at the place where the nozzle was found
        reactor = self.printer.get_reactor()
        tick_time, ticks = ffi_lib.winch_homing_tick_time(), 0
        torque = chelper.get_ffi()[0].new('double[]', len(self.drives))
        last_tick, passed = reactor.monotonic(), 1
        while 1:
            if self.toolhead.mcu.is_fileoutput():
                self.toolhead.dwell(tick_time)
            else:
                now = reactor.pause(last_tick + tick_time)
                passed = max(1, int((now - last_tick) / tick_time))
                last_tick += passed * tick_time
            turns = self.read_encoders()
            self._check_running()
            status = ffi_lib.winch_homing_tick(homing, turns, passed, torque)
            if status:
                break
            self.in_torque_mode, ticks = True, ticks + 1
            for i, drive in enumerate(self.drives):
                self._set_torque(drive, torque[i])
                if ticks <= 2: # twice, in case that a message gets lost
                    self._set_mode(drive, TORQUE_CONTROL)
        if status != 1:
            error = ffi_lib.winch_homing_error(homing)
            raise self.printer.command_error(
                "Homing failed: %s" % (HOMING_ERRORS.get(error, "unknown"),))
        return turns
    def home(self, kin, homing_state):
        kin.clear_homing_state('xyz')
        try:
            self._home(kin, homing_state)
        except:
            kin.clear_homing_state('xyz')
            if self.in_torque_mode:
                self._stop()
            kin.flex_helper.end_tuning(False)
            raise
        kin.flex_helper.end_tuning(True)
    def _home(self, kin, homing_state):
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
        turns = self._search(ffi_lib, homing)
        pos = ffi_main.new('double[3]')
        expected_error = ffi_main.new('double[1]')
        extra_turns = ffi_main.new('double[]', num)
        ffi_lib.winch_homing_finish(homing, pos, expected_error, extra_turns)
        self._hand_over([t + e for t, e in zip(turns, extra_turns)])
        duration = toolhead.get_last_move_time() - start_time
        self.printer.lookup_object('gcode').respond_info(
            "Found the nozzle at X%.1f Y%.1f Z%.1f after %.1f s,"
            " to about %.1f mm" % (*pos, duration, expected_error[0]))
        # Now the usual motion planning can take over
        kin.forget_transition()
        homing_state.set_axes([0, 1, 2])
        toolhead.set_position([*pos] + toolhead.get_position()[3:], 'xyz')
        top = [pos[0], pos[1], max(pos[2], 0.) + self.tuning_height]
        lift = (self.tuning_height > LIFT_HEIGHT
                and kin.flex_helper.is_tuning())
        if lift and not kin.flex_helper.is_reachable(top):
            lift = False
            self.printer.lookup_object('gcode').respond_info(
                "G28 skipped the strain storage tuning lift:"
                " strain_tuning_height is out of reach")
        if lift:
            # Strain storage tuning: pay the lower lines out further, and wind
            # them in again on the way down, at a known pull
            toolhead.manual_move([None, None, top[2]], TUNING_SPEED)
            toolhead.manual_move([0., 0., LIFT_HEIGHT], TUNING_SPEED)
        else:
            toolhead.manual_move([None, None, max(pos[2], 0.) + LIFT_HEIGHT],
                                 TRAVEL_SPEED)
        toolhead.manual_move([0., 0., 0.], TRAVEL_SPEED)
        toolhead.wait_moves()
        turns = self.read_encoders()
        self._check_running()
        for drive, value in zip(self.drives, turns):
            drive.reference = value
    def _hand_over(self, hold):
        # Back to position mode. How to ask a drive for its mode depends on its
        # firmware, so tell it twice, and check in between that the motors stand
        # still.
        for drive, value in zip(self.drives, hold):
            self._hold_at(drive, value)
        if self.toolhead.mcu.is_fileoutput():
            self.toolhead.dwell(HOLD_TIME)
        else:
            reactor = self.printer.get_reactor()
            reactor.pause(reactor.monotonic() + HOLD_TIME)
        for drive, value, now in zip(self.drives, hold, self.read_encoders()):
            if abs(now - value) > MAX_SLIP:
                raise self.printer.command_error(
                    "Homing failed: %s does not hold its position"
                    % (drive.name,))
        for drive, value in zip(self.drives, hold):
            self._hold_at(drive, value)
        self._check_running()
        self.in_torque_mode = False
    # This must not raise anything, or some motors would go on pulling
    def _stop(self):
        try:
            self.read_encoders()
        except Exception:
            logging.exception("Homing stops with old encoder readings")
        self._hold_all()
        self.in_torque_mode = False
    def _hold_all(self):
        # Hold every motor where its drive last said it was
        for drive in self.drives:
            try:
                self._hold_at(drive, drive.turns)
            except Exception:
                logging.exception("Unable to stop motor %s", drive.name)

def load_config(config):
    return HangprinterDrives(config)
