# Code for handling the kinematics of cable winch robots
#
# Copyright (C) 2018-2021  Kevin O'Connor <kevin@koconnor.net>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import math
import stepper, mathutil, chelper


class WinchFlexHelper:
    ANCHOR_MODES = {'none': 0, 'last_on_top': 1, 'all_on_top': 2, 'cube_corner': 3}
    ANCHOR_MODE_NAMES = {v: k for k, v in ANCHOR_MODES.items()}
    ALGORITHMS = {'tikhonov': 0, 'qp': 1}
    ALGO_NAMES = {v: k for k, v in ALGORITHMS.items()}

    def __init__(self, anchors, attachments, config, pulley_radii=None,
                 swivel_axes=None):
        self._anchors = tuple(anchors)
        self._attachments = tuple(attachments)
        self.num = len(self._anchors)
        self._pulley_radii = tuple(pulley_radii or (0.,) * self.num)
        self._swivel_axes = tuple(swivel_axes or ((0., 0., 0.),) * self.num)
        self.origin_distances = ()
        self.ptr = None
        self.flex_compensation_algorithm_name = 'qp'
        self.flex_compensation_algorithm = self.ALGORITHMS[self.flex_compensation_algorithm_name]
        self.ignore_gravity = False
        self.ignore_pretension = False
        self.ffi_main = self.ffi_lib = None
        self._read_config(config)
        if not self.num:
            return
        self.ffi_main, self.ffi_lib = chelper.get_ffi()
        self.ptr = self.ffi_main.gc(
            self.ffi_lib.winch_flex_alloc(), self.ffi_lib.winch_flex_free)
        self._configure()
        self.set_active(self.enabled)

    def _read_config(self, config):
        self.anchor_mode = config.getchoice('winch_anchor_mode', self.ANCHOR_MODES, default='none')
        if self.anchor_mode == 3 and self.num != 8:
            raise config.error("CubeCorner anchor mode requires exactly 8 anchors")
        self.buildup_factor = config.getfloat('winch_buildup_factor', 0., minval=0.)
        self.mover_weight = config.getfloat('winch_mover_weight', 0., minval=0.)
        # Numeric values in existing configurations may be effective stiffness.
        # An explicit intrinsic EA can select the calibrated startup behavior.
        option = 'winch_spring_constant'
        spring = config.get(option, '0').split()
        intrinsic = bool(spring and spring[0] == 'intrinsic')
        try:
            if len(spring) != (2 if intrinsic else 1):
                raise ValueError()
            self.spring_constant = float(spring[-1])
        except ValueError:
            raise config.error("winch_spring_constant expects a number or 'intrinsic <EA>'")
        valid_ea = 0. < self.spring_constant < math.inf
        if not math.isfinite(self.spring_constant) or self.spring_constant < 0. or (intrinsic and not valid_ea):
            raise config.error("winch_spring_constant must be finite and intrinsic EA must be positive")
        self.enabled = intrinsic
        self.spool_flattening = config.getfloat(
            'winch_spool_flattening', 0., minval=0.)
        self.strained_spool_storage = config.getboolean(
            'winch_strained_spool_storage', self.enabled and not self.buildup_factor)
        if not math.isfinite(self.spool_flattening):
            raise config.error("winch_spool_flattening must be finite")
        if self.buildup_factor and (self.spool_flattening
                                    or self.strained_spool_storage):
            raise config.error(
                "winch_buildup_factor cannot be combined with"
                " winch_spool_flattening or winch_strained_spool_storage")
        if (self.spool_flattening or self.strained_spool_storage) and not valid_ea:
            raise config.error(
                "Spool flattening and strained storage need flex compensation"
                " with a positive, finite winch_spring_constant")
        if self.num:
            default_min = tuple(0. for _ in range(self.num))
            default_max = tuple(120. for _ in range(self.num))
            default_guy_wires = tuple(0. for _ in range(self.num))
            default_mechanical_advantage = tuple(1 for _ in range(self.num))
            self.min_force = list(config.getfloatlist(
                'winch_min_force', default_min, count=self.num))
            self.max_force = list(config.getfloatlist(
                'winch_max_force', default_max, count=self.num))
            self.guy_wires = list(config.getfloatlist(
                'winch_guy_wire_lengths', default_guy_wires, count=self.num))
            self.mechanical_advantage = list(config.getintlist(
                'winch_mechanical_advantage', default_mechanical_advantage, count=self.num))
            self.lines_per_axis = list(config.getintlist(
                'winch_lines_per_axis', tuple(1 for _ in range(self.num)),
                count=self.num))
            # Direction-total tension when the motors were zeroed at the origin (G5)
            self.home_tension = list(config.getfloatlist(
                'winch_home_tension', tuple(0. for _ in range(self.num)),
                count=self.num))
            # Optional direction-total tension at which prewound drum material was stored (S6; default 0 N)
            self.initial_storage_tension = list(config.getfloatlist(
                'winch_initial_storage_tension', tuple(0. for _ in range(self.num)),
                count=self.num))
            if any(not math.isfinite(val) or val < 0. for val in self.initial_storage_tension):
                raise config.error(
                    "winch_initial_storage_tension must contain finite values >= 0")
            self.effector_reeving_lengths = list(config.getfloatlist(
                'winch_effector_reeving_lengths', default_guy_wires,
                count=self.num))
            if any(not math.isfinite(val) or val < 0.
                   for val in self.effector_reeving_lengths):
                raise config.error(
                    "winch_effector_reeving_lengths must contain finite values >= 0")
            # Optional L3 series structural compliance per axis in mm/N (default 0.0, never enters S4 spool storage)
            self.structural_compliance = list(config.getfloatlist(
                'winch_structural_compliance', tuple(0. for _ in range(self.num)),
                count=self.num))
            if any(not math.isfinite(val) or val < 0. for val in self.structural_compliance):
                raise config.error(
                    "winch_structural_compliance must contain finite values >= 0")
        else:
            self.min_force = []
            self.max_force = []
            self.guy_wires = []
            self.effector_reeving_lengths = []
            self.mechanical_advantage = []
            self.lines_per_axis = []
            self.home_tension = []
            self.initial_storage_tension = []
            self.structural_compliance = []
        algo_choices = list(self.ALGORITHMS.keys())
        self.flex_compensation_algorithm_name = config.getchoice(
            'flex_compensation_algorithm', algo_choices, default='qp')
        self.flex_compensation_algorithm = self.ALGORITHMS[self.flex_compensation_algorithm_name]
        self.ignore_gravity = config.getboolean('ignore_gravity', False)
        self.ignore_pretension = config.getboolean('ignore_pretension', False)

    def _configure(self):
        anchors_flat = [float(coord) for anchor in self._anchors for coord in anchor]
        anchors_c = self.ffi_main.new("double[]", anchors_flat)
        attachments_c = self.ffi_main.new("double[]", [
            float(coord) for attachment in self._attachments
            for coord in attachment])
        min_c = self.ffi_main.new("double[]", self.min_force)
        max_c = self.ffi_main.new("double[]", self.max_force)
        guy_ptr = self.ffi_main.new("double[]", self.guy_wires)
        self.ffi_lib.winch_flex_configure(
            self.ptr, self.num, anchors_c, attachments_c,
            self.buildup_factor, self.mover_weight,
            self.spring_constant, min_c, max_c,
            guy_ptr, self.flex_compensation_algorithm,
            self.ignore_gravity, self.ignore_pretension, self.mechanical_advantage,
            self.lines_per_axis, self.spool_flattening,
            self.strained_spool_storage)
        self.ffi_lib.winch_flex_set_swivels(
            self.ptr, self.ffi_main.new("double[]", list(self._pulley_radii)),
            self.ffi_main.new("double[]", [
                float(c) for axis in self._swivel_axes for c in axis]),
            self.ffi_main.new("double[]", self.home_tension))
        self.set_initial_storage_tension(self.initial_storage_tension)
        self.set_structural_compliance(self.structural_compliance)
        if not self.ffi_lib.winch_flex_set_effector_reeving_lengths(
                self.ptr, self.ffi_main.new("double[]", self.effector_reeving_lengths)):
            raise ValueError("Unable to configure effector reeving lengths")
        self.origin_distances = tuple(self.calc_arrays((0., 0., 0.))[0])
        self.set_anchor_mode(self.anchor_mode)

    def set_initial_storage_tension(self, values):
        parsed = [float(v) for v in values]
        if len(parsed) != self.num:
            raise ValueError(
                f"Expected {self.num} initial storage tensions, got {len(parsed)}")
        if any(not math.isfinite(val) or val < 0. for val in parsed):
            raise ValueError("Initial storage tensions must be finite and >= 0")
        self.initial_storage_tension = parsed
        if not self.ptr or self.ffi_lib is None or not self.num:
            return
        if not self.ffi_lib.winch_flex_set_initial_storage_tension(
                self.ptr, self.ffi_main.new("double[]", self.initial_storage_tension)):
            raise ValueError("Unable to configure initial storage tension")

    def set_structural_compliance(self, values):
        parsed = [float(v) for v in values]
        if len(parsed) != self.num:
            raise ValueError(
                f"Expected {self.num} structural compliances, got {len(parsed)}")
        if any(not math.isfinite(val) or val < 0. for val in parsed):
            raise ValueError("Structural compliances must be finite and >= 0")
        self.structural_compliance = parsed
        if not self.ptr or self.ffi_lib is None or not self.num:
            return
        if not self.ffi_lib.winch_flex_set_structural_compliance(
                self.ptr, self.ffi_main.new("double[]", self.structural_compliance)):
            raise ValueError("Unable to configure structural compliance")

    def set_anchor_mode(self, mode):
        if mode not in self.ANCHOR_MODE_NAMES or (mode == 3 and self.num != 8):
            raise ValueError("Anchor mode must be 0..3; CubeCorner requires exactly 8 anchors")
        if not self.ffi_lib.winch_flex_set_anchor_mode(self.ptr, mode):
            raise ValueError("Unable to configure winch anchor mode")
        self.anchor_mode = mode

    def is_reachable(self, position):
        return bool(self.ffi_lib.winch_flex_is_reachable(self.ptr, *position[:3]))

    def get_ptr(self):
        if self.ptr is not None:
            return self.ptr
        if self.ffi_main is None:
            self.ffi_main, _ = chelper.get_ffi()
        return self.ffi_main.NULL

    def is_active(self):
        return bool(self.ptr) and bool(self.enabled)

    def set_active(self, enable):
        enable = bool(enable)
        self.enabled = enable
        if self.ptr and self.ffi_lib is not None:
            self.ffi_lib.winch_flex_set_enabled(self.ptr, 1 if enable else 0)
        return self.is_active()
    def set_spool_params(self, index, rotation_distance, steps_per_rotation):
        if not self.ptr or self.ffi_lib is None:
            return
        self.ffi_lib.winch_flex_set_spool_params(
            self.ptr, index, rotation_distance, steps_per_rotation)
    def motor_to_line_pos(self, index, motor_pos):
        if not self.ptr or self.ffi_lib is None:
            return motor_pos
        return self.ffi_lib.winch_flex_motor_to_line_pos(
            self.ptr, index, motor_pos)

    def config_valid(self):
        return True

    def get_algorithm_name(self):
        return self.flex_compensation_algorithm_name

    def _sheave_snapshot(self, sheave_routes):
        if len(sheave_routes) != self.num:
            raise ValueError("Expected one sheave route per axis")
        # Keep each backing buffer alive for the entire C call.
        buffers = [self.ffi_main.new("struct hp_sheave_contact[]", contacts)
                   for _, contacts in sheave_routes]
        routes = self.ffi_main.new("struct hp_sheave_route[]", [
            (before, len(buffer), buffer)
            for (before, _), buffer in zip(sheave_routes, buffers)])
        return buffers, routes

    def calc_arrays(self, pos, sheave_routes=None, use_checkpoint=False):
        """Evaluate one pose. Optional routes are (carrying_before, contacts)
        in axis order. Each contact supplies (signed drop N, grip ratio,
        carrying_after). The snapshot applies only to this query.
        """
        if not self.ptr or not self.num:
            return [], []
        distances = self.ffi_main.new("double[]", self.num)
        flex = self.ffi_main.new("double[]", self.num)
        if sheave_routes is None and not use_checkpoint:
            self.ffi_lib.winch_flex_calc_arrays(self.ptr, *pos[:3], distances, flex)
        else:
            routes = self.ffi_main.NULL
            count = 0
            if sheave_routes is not None:
                buffers, routes = self._sheave_snapshot(sheave_routes)
                count = len(buffers)
            if not self.ffi_lib.winch_flex_calc_at_state(
                    self.ptr, *pos[:3], 1 if use_checkpoint else 0,
                    routes, count, distances, flex):
                msg = ("Invalid sheave state or pose" if sheave_routes is not None
                       else "Invalid pose or inactive checkpoint flex model")
                raise ValueError(msg)
        return ([distances[i] for i in range(self.num)],
                [flex[i] for i in range(self.num)])

    def prepare_flush(self, trapq, step_gen_time, clear_history_time=0.):
        if not self.ptr or self.ffi_lib is None or trapq == self.ffi_main.NULL:
            return
        self.ffi_lib.winch_flex_prepare_flush(
            self.ptr, trapq, float(step_gen_time), float(clear_history_time))

    def reset_physics_state(self):
        if not self.ptr or self.ffi_lib is None:
            return
        self.ffi_lib.winch_flex_reset_physics_state(self.ptr)

    def save_checkpoint(self, print_time=0.):
        if not self.ptr or self.ffi_lib is None:
            return
        self.ffi_lib.winch_flex_save_checkpoint(self.ptr, float(print_time))

    def commit_pose(self, pos):
        if not self.ptr or self.ffi_lib is None:
            return
        self.ffi_lib.winch_flex_commit_pose(self.ptr, float(pos[0]), float(pos[1]), float(pos[2]))

    def reconcile_pose(self, pos, from_checkpoint=False):
        if not self.ptr or self.ffi_lib is None:
            return
        self.ffi_lib.winch_flex_reconcile_pose(
            self.ptr, float(pos[0]), float(pos[1]), float(pos[2]),
            1 if from_checkpoint else 0)

    def reconcile_motor_positions(self, motor_pos, pose_hint, from_checkpoint=False):
        if not self.ptr or self.ffi_lib is None or not self.num:
            return
        if len(motor_pos) != self.num:
            raise ValueError(f"Expected {self.num} motor positions, got {len(motor_pos)}")
        mp = self.ffi_main.new("double[]", [float(v) for v in motor_pos])
        self.ffi_lib.winch_flex_reconcile_motor_positions(
            self.ptr, mp, float(pose_hint[0]), float(pose_hint[1]), float(pose_hint[2]),
            1 if from_checkpoint else 0)

    def discard_after(self, print_time):
        self.discard_after_ex(None, print_time, mark_uncertain=False)

    def discard_after_ex(self, trapq, print_time, mark_uncertain=False):
        if not self.ptr or self.ffi_lib is None:
            return
        tq_ptr = (trapq if isinstance(trapq, self.ffi_main.CData) and trapq != self.ffi_main.NULL
                  else self.ffi_main.NULL)
        self.ffi_lib.winch_flex_discard_after_ex(
            self.ptr, tq_ptr, float(print_time), 1 if mark_uncertain else 0)

    def rebase_pose(self, pos):
        if not self.ptr or self.ffi_lib is None:
            return
        self.ffi_lib.winch_flex_rebase_pose(
            self.ptr, float(pos[0]), float(pos[1]), float(pos[2]))

    def set_shaper(self, shaper_sk=None):
        if not self.ptr or self.ffi_lib is None:
            return
        sk_ptr = shaper_sk if shaper_sk is not None else self.ffi_main.NULL
        self.ffi_lib.winch_flex_set_shaper(self.ptr, sk_ptr)

    def set_uncertain(self, uncertain):
        if not self.ptr or self.ffi_lib is None:
            return
        self.ffi_lib.winch_flex_set_uncertain(self.ptr, 1 if uncertain else 0)

    def is_tuning(self):
        # Homing has tuned the strain storage, and G28 has not ended yet
        if not self.ptr or self.ffi_lib is None:
            return False
        return bool(self.ffi_lib.winch_flex_is_tuning(self.ptr))

    def end_tuning(self, success):
        # G28 has ended; a failure after the strain storage tuning leaves the
        # spool history uncertain
        if not self.ptr or self.ffi_lib is None:
            return
        self.ffi_lib.winch_flex_end_tuning(self.ptr, 1 if success else 0)

    def is_uncertain(self):
        if not self.ptr or self.ffi_lib is None:
            return False
        return bool(self.ffi_lib.winch_flex_is_uncertain(self.ptr))

    def is_spool_tracked(self):
        if not self.ptr or self.ffi_lib is None:
            return False
        return bool(self.ffi_lib.winch_flex_is_spool_tracked(self.ptr))

    def get_spool_summary(self, axis, use_checkpoint=False):
        if not self.ptr or self.ffi_lib is None:
            return (0., 0., 0)
        enc_out = self.ffi_main.new("double[1]")
        rest_out = self.ffi_main.new("double[1]")
        cnt_out = self.ffi_main.new("int[1]")
        self.ffi_lib.winch_flex_get_spool_summary(
            self.ptr, int(axis), 1 if use_checkpoint else 0,
            enc_out, rest_out, cnt_out)
        return (float(enc_out[0]), float(rest_out[0]), int(cnt_out[0]))


def _parse_m569_address(raw_value):
    if raw_value is None:
        return None
    text = str(raw_value).strip()
    if not text:
        return None
    parts = text.split('.', 1)
    can_address = int(parts[0])
    driver = 0
    if len(parts) > 1 and parts[1]:
        driver = int(parts[1])
    return {'can_address': can_address, 'driver': driver}


class WinchKinematics:
    # Pose where the motors were declared at startup, until they reel in the
    # modeled line stretch there. None once the lines hold what flex assumes.
    _unstretched_pose = None
    # Line length each motor already moved in a transition that then failed
    _partial_transition = {}
    # [hangprinter_drives], if configured. Moves then need homing first.
    homing_drives = None
    _homed_axes = 'xyz'
    def __init__(self, toolhead, config):
        self.printer = config.get_printer()
        self.toolhead = toolhead
        self._homing_in_progress = False
        self._last_forward = None
        # Setup steppers at each anchor
        self.steppers = []
        self.anchors = []
        self.attachments = []
        self.m569_driver_descriptors = []
        pulley_radii, swivel_axes = [], []
        for i in range(26):
            name = 'stepper_' + chr(ord('a') + i)
            if i >= 3 and not config.has_section(name):
                break
            stepper_config = config.getsection(name)
            s = stepper.PrinterStepper(stepper_config)
            self.steppers.append(s)
            self.m569_driver_descriptors.append({
                'stepper_name': name,
                'motor_address': _parse_m569_address(
                    stepper_config.get('m569_address', None)),
            })
            a = tuple(stepper_config.getfloat('anchor_' + n) for n in 'xyz')
            self.anchors.append(a)
            self.attachments.append(tuple(
                stepper_config.getfloat('attachment_' + n, 0.)
                for n in 'xyz'))
            # A swivel pulley anchor is where the line enters the pulley
            radius = stepper_config.getfloat('pulley_radius', 0., minval=0.)
            axis = tuple(stepper_config.getfloat('swivel_axis_' + n, 0.)
                         for n in 'xyz')
            if radius > 0. and not any(axis):
                raise stepper_config.error(
                    "Swivel pulley needs a nonzero swivel_axis")
            pulley_radii.append(radius)
            swivel_axes.append(axis)
        self.flex_helper = WinchFlexHelper(
            self.anchors, self.attachments, config, pulley_radii, swivel_axes)
        self.force_move = self.printer.lookup_object('force_move')
        self.stepper_enable = self.printer.lookup_object('stepper_enable')
        self.pretension_speed = config.getfloat(
            'flex_pretension_speed', 5., minval=0.001)
        self.pretension_accel = config.getfloat(
            'flex_pretension_accel', 0., minval=0.)
        self.pretension_min_delta = config.getfloat(
            'flex_pretension_min_delta', 0.0005, minval=0.)
        gcode = self.printer.lookup_object('gcode')
        gcode.register_command(
            'M666', self.cmd_M666,
            desc="Toggle winch flex compensation. Use M666 F0/F1.")
        gcode.register_command(
            'WINCH_RESET_SPOOL_HISTORY', self.cmd_WINCH_RESET_SPOOL_HISTORY,
            desc=("Explicitly initialize spool winding history to winch_initial_storage_tension "
                  "(default 0 N; optional TENSION=...) and clear uncertainty at standstill."))
        flex_ptr = self.flex_helper.get_ptr()
        if not flex_ptr:
            raise config.error("Failed to initialise winch flex helper")
        self._raw_stepper_kins = []
        for idx, s in enumerate(self.steppers):
            rdist, steps_per_rot = s.get_rotation_distance()
            self.flex_helper.set_spool_params(idx, rdist, steps_per_rot)
            s.setup_itersolve('winch_stepper_alloc', flex_ptr, idx)
            self._raw_stepper_kins.append(s.get_stepper_kinematics())
            s.set_trapq(toolhead.get_trapq())
        # Anchor extents for status; workspace checks use the configured mode.
        acoords = list(zip(*self.anchors))
        self.axes_min = toolhead.Coord([min(a) for a in acoords])
        self.axes_max = toolhead.Coord([max(a) for a in acoords])
        # Initial boot state has unknown drum history until explicit WINCH_RESET_SPOOL_HISTORY; rebase without clearing it.
        self.set_position([0., 0., 0.], "xyz")
        if self.flex_helper.is_active():
            self._unstretched_pose = [0., 0., 0.]
        # Register timeline flush callback and homing/shutdown hooks
        self.motion_queuing = self.printer.lookup_object('motion_queuing', None)
        if self.motion_queuing is not None and hasattr(self.motion_queuing, 'register_flush_callback'):
            self.motion_queuing.register_flush_callback(self._on_flush, can_add_trapq=False)
        if hasattr(self.printer, 'register_event_handler'):
            self.printer.register_event_handler("homing:homing_move_begin", self._on_homing_move_begin)
            self.printer.register_event_handler("homing:homing_move_end", self._on_homing_move_end)
            self.printer.register_event_handler("klippy:shutdown", self._on_shutdown)
        # Halley/LM hybrid parameters for the forward transform (3T only)
        self._halley_eta = 1e-3
        self._halley_tol = 1e-3
        self._halley_max_iters = 30
        self._halley_hybrid_iters = 3
    def _sync_active_shaper(self):
        sk = self.steppers[0].get_stepper_kinematics() if self.steppers else None
        raw_kins = getattr(self, '_raw_stepper_kins', None)
        raw_sk = raw_kins[0] if raw_kins else None
        shaper = sk if (sk is not None and raw_sk is not None and sk != raw_sk) else None
        self.flex_helper.set_shaper(shaper)
    def _on_flush(self, flush_time, step_gen_time):
        th = getattr(self, 'toolhead', None)
        if th is None:
            return
        self._sync_active_shaper()
        trapq = th.get_trapq()
        mq = getattr(self, 'motion_queuing', None)
        if mq is not None and not getattr(mq, 'can_pause', True):
            kin_delay = float(getattr(mq, 'kin_flush_delay', 0.001) or 0.001)
            clear_t = max(0., float(step_gen_time) - kin_delay - 30.0)
        else:
            clear_t = float(getattr(mq, 'clear_history_time', 0.) or 0.)
        self.flex_helper.prepare_flush(trapq, step_gen_time, clear_t)
    def _on_homing_move_begin(self, homing_state):
        th = getattr(self, 'toolhead', None)
        t = 0.
        if th is not None:
            if hasattr(th, 'flush_step_generation'):
                th.flush_step_generation()
            if hasattr(th, 'get_last_move_time'):
                val = th.get_last_move_time()
                if isinstance(val, (int, float)):
                    t = float(val)
        self.flex_helper.save_checkpoint(t)
        self._homing_in_progress = True
    def _on_homing_move_end(self, homing_state):
        self._homing_in_progress = False
        th = getattr(self, 'toolhead', None)
        t = 0.
        if th is not None and hasattr(th, 'get_last_move_time'):
            val = th.get_last_move_time()
            if isinstance(val, (int, float)):
                t = float(val)
        self.flex_helper.save_checkpoint(t)
    def _on_shutdown(self):
        self._homing_in_progress = False
        self._sync_active_shaper()
        printer = getattr(self, 'printer', None)
        th = getattr(self, 'toolhead', None)
        trapq = th.get_trapq() if th is not None and hasattr(th, 'get_trapq') else None
        if printer is None or not hasattr(printer, 'lookup_object'):
            self.flex_helper.set_uncertain(True)
            return
        mcu = printer.lookup_object('mcu', None)
        if mcu is None or not hasattr(mcu, 'estimated_print_time'):
            self.flex_helper.set_uncertain(True)
            return
        try:
            reactor = printer.get_reactor()
            est = float(mcu.estimated_print_time(reactor.monotonic()))
        except Exception:
            self.flex_helper.set_uncertain(True)
            return
        self.flex_helper.discard_after_ex(trapq, est, mark_uncertain=True)
    def get_steppers(self):
        return list(self.steppers)
    def calc_position(self, stepper_positions, sheave_routes=None, use_checkpoint=None):
        flex_ptr = self.flex_helper.get_ptr()
        ffi_main, ffi_lib = self.flex_helper.ffi_main, self.flex_helper.ffi_lib
        if not flex_ptr or ffi_main is None or ffi_lib is None:
            return [None, None, None]
        try:
            motor_pos = [stepper_positions[s.get_name()] for s in self.steppers]
        except KeyError:
            return [None, None, None]
        motor_c = ffi_main.new("double[]", motor_pos)
        guess = self._last_forward if self._last_forward is not None else [0., 0., 0.]
        guess_c = ffi_main.new("double[3]", guess)
        out_pos = ffi_main.new("double[3]")
        out_cost = ffi_main.new("double[1]")
        out_iters = ffi_main.new("int[1]")
        routes = ffi_main.NULL
        count = 0
        if sheave_routes is not None:
            buffers, routes = self.flex_helper._sheave_snapshot(sheave_routes)
            count = len(buffers)
        if use_checkpoint is None:
            use_checkpoint = bool(getattr(self, '_homing_in_progress', False))
        ok = ffi_lib.winch_forward_solve_at_state(
            flex_ptr, motor_c, guess_c,
            self._halley_eta, self._halley_tol,
            self._halley_hybrid_iters, self._halley_max_iters,
            out_pos, out_cost, out_iters, routes, count,
            1 if use_checkpoint else 0)
        if not ok:
            return [None, None, None]
        result = [out_pos[0], out_pos[1], out_pos[2]]
        if sheave_routes is None and not use_checkpoint:
            self._last_forward = result
        return result
    def use_homing_drives(self, homing_drives):
        self.homing_drives = homing_drives
        self._homed_axes = ''
    def set_position(self, newpos, homing_axes):
        self._homed_axes = ''.join(
            a for a in 'xyz' if a in self._homed_axes or a in homing_axes)
        if getattr(self, '_homing_in_progress', False):
            self.flex_helper.reconcile_pose(newpos, from_checkpoint=True)
            th = getattr(self, 'toolhead', None)
            t = 0.
            if th is not None and hasattr(th, 'get_last_move_time'):
                val = th.get_last_move_time()
                if isinstance(val, (int, float)):
                    t = float(val)
            self.flex_helper.save_checkpoint(t)
        elif len(newpos) >= 3:
            self._sync_active_shaper()
            th = getattr(self, 'toolhead', None)
            pt = getattr(th, 'print_time', None)
            if isinstance(pt, (int, float)):
                trapq = th.get_trapq() if hasattr(th, 'get_trapq') else None
                self.flex_helper.discard_after_ex(trapq, pt, mark_uncertain=False)
            self.flex_helper.rebase_pose(newpos)
        for s in self.steppers:
            s.set_position(newpos)
        if len(newpos) >= 3:
            self._last_forward = list(newpos[:3])
            if self._unstretched_pose is not None:
                self._unstretched_pose = list(newpos[:3])
    def clear_homing_state(self, clear_axes):
        if self.homing_drives is not None:
            self._homed_axes = ''.join(
                a for a in self._homed_axes if a not in clear_axes)
    def home(self, homing_state):
        # Ordinary homing only rebases software coordinates; it does not unwind/re-preload
        # the physical drum and must preserve tracked coils and any sticky uncertainty.
        if hasattr(self.toolhead, 'flush_step_generation'):
            self.toolhead.flush_step_generation()
        self._homing_in_progress = False
        if self.homing_drives is not None:
            # Find the nozzle by means of the motor encoders
            self.homing_drives.home(self, homing_state)
            return
        homing_state.set_axes([0, 1, 2])
        homing_state.set_homed_position([0., 0., 0.])
        if self._transition_pending():
            # Startup enabled flex, so apply the stretch once as M666 F1 does.
            self._wait_for_winch_moves()
            current_pos = list(self.toolhead.get_position())
            try:
                self._move_to_flex_state(
                    current_pos, self._physical_motor_positions())
            except Exception:
                self.set_position(current_pos, "")
                raise
    def check_move(self, move):
        if self._homed_axes != 'xyz':
            raise move.move_error("Must home axis first")
        if not self.flex_helper.is_reachable(move.end_pos):
            raise move.move_error("Move outside configured winch workspace")
    def get_status(self, eventtime):
        # XXX - homed_checks and rail limits not implemented
        axes = []
        for idx in range(self.flex_helper.num):
            enc_mm, rest_mm, coils = self.flex_helper.get_spool_summary(idx, False)
            axes.append({
                'enc_mm': enc_mm,
                'rest_mm': rest_mm,
                'correction_mm': rest_mm - enc_mm,
                'coils': coils,
            })
        return {
            'homed_axes': self._homed_axes,
            'axis_minimum': self.axes_min,
            'axis_maximum': self.axes_max,
            'spool_history': {
                'tracked': self.flex_helper.is_spool_tracked(),
                'compensated': self.flex_helper.is_active(),
                'uncertain': self.flex_helper.is_uncertain(),
                'initial_storage_tension': list(self.flex_helper.initial_storage_tension),
                'structural_compliance': list(self.flex_helper.structural_compliance),
                'effector_reeving_lengths': list(self.flex_helper.effector_reeving_lengths),
                'axes': axes,
            },
        }

    def _wait_for_winch_moves(self):
        self.toolhead.wait_moves()
        # File output has no MCU clock to wait for. Generate queued steps
        # with the old winch geometry before changing it.
        if self.toolhead.mcu.is_fileoutput():
            self.toolhead.flush_step_generation()

    def cmd_WINCH_RESET_SPOOL_HISTORY(self, gcmd):
        """Explicitly initialize spool winding history to uniform baseline and clear uncertainty.

        Physical precondition: the machine is at standstill and all drums physically hold
        uniform prewound material at the configured winch_initial_storage_tension baseline
        (default 0 N, independent of winch_home_tension), or at the optional TENSION= estimate.
        """
        self._wait_for_winch_moves()
        raw_tension = gcmd.get('TENSION', None)
        if isinstance(raw_tension, str) and raw_tension.strip():
            try:
                parsed = [float(part.strip()) for part in raw_tension.split(',')]
            except ValueError as exc:
                raise gcmd.error(f"Invalid TENSION value: {exc}")
            if len(parsed) == 1:
                parsed = parsed * self.flex_helper.num
            if len(parsed) != self.flex_helper.num or any(
                    not math.isfinite(val) or val < 0. for val in parsed):
                raise gcmd.error(
                    "TENSION must contain 1 or %d finite values >= 0"
                    % (self.flex_helper.num,))
            self.flex_helper.set_initial_storage_tension(parsed)
        current_pos = list(self.toolhead.get_position())
        self.flex_helper.reset_physics_state()
        if len(current_pos) >= 3:
            if any(abs(float(c)) > 1e-12 for c in current_pos[:3]):
                self.flex_helper.rebase_pose(current_pos)
            for s in self.steppers:
                s.set_position(current_pos)
            self._last_forward = list(current_pos[:3])
        gcmd.respond_info("Winch spool history reset and uncertainty cleared.")

    def _transition_pending(self):
        return (self._unstretched_pose is not None
                or bool(self._partial_transition))

    def forget_transition(self):
        # Homing has just given the lines the stretch that flex assumes
        self._unstretched_pose = None
        self._partial_transition = {}

    def _physical_motor_positions(self):
        # Flex that starts enabled counts the line stretch in every commanded
        # position. Leave it out until the motors have reeled it in.
        commanded = [s.get_commanded_position()
                     + self._partial_transition.get(s.get_name(), 0.)
                     for s in self.steppers]
        pose = self._unstretched_pose
        if pose is None:
            return commanded
        stretched = [s.calc_position_from_coord(pose) for s in self.steppers]
        self.flex_helper.set_active(False)
        try:
            unstretched = [s.calc_position_from_coord(pose)
                           for s in self.steppers]
        finally:
            self.flex_helper.set_active(True)
        return [pos - with_flex + without for pos, with_flex, without
                in zip(commanded, stretched, unstretched)]

    def _move_to_flex_state(self, current_pos, previous_motor_positions):
        adjustments = self._apply_flex_transition(
            current_pos, previous_motor_positions)
        self._unstretched_pose = None
        self._partial_transition = {}
        delta_map = dict(adjustments)
        executed = [prev + delta_map.get(s.get_name(), 0.)
                    for prev, s in zip(previous_motor_positions, self.steppers)]
        self.flex_helper.reconcile_motor_positions(
            executed, current_pos, from_checkpoint=False)
        self.set_position(current_pos, "")
        return adjustments

    def _apply_flex_transition(self, current_pos, previous_motor_positions):
        moves = []
        for stepper, previous in zip(self.steppers, previous_motor_positions):
            target = stepper.calc_position_from_coord(current_pos)
            delta = target - previous
            if abs(delta) <= self.pretension_min_delta:
                continue
            moves.append((stepper, delta))
        if not moves:
            return []
        stepper_names = [s.get_name() for s, _ in moves]
        self.stepper_enable.set_motors_enable(stepper_names, True)
        speed = max(self.pretension_speed, 0.001)
        accel = self.pretension_accel
        for stp, delta in moves:
            self.force_move.manual_move(stp, delta, speed, accel)
            name = stp.get_name()
            self._partial_transition = dict(
                self._partial_transition,
                **{name: self._partial_transition.get(name, 0.) + delta})
        return [(stp.get_name(), delta) for stp, delta in moves]

    def cmd_M666(self, gcmd):
        mode = gcmd.get_int('A', None, minval=0, maxval=3)
        if mode is not None:
            if mode == 3 and self.flex_helper.num != 8:
                raise gcmd.error("CubeCorner anchor mode requires exactly 8 anchors")
            self._wait_for_winch_moves()
            self.flex_helper.set_anchor_mode(mode)
        param = gcmd.get_int('F', None)
        if param is None:
            state = "enabled" if self.flex_helper.is_active() else "disabled"
            algo = self.flex_helper.get_algorithm_name()
            gcmd.respond_info(
                "Winch flex compensation is %s (algo=%s, anchor_mode=%s)"
                % (state, algo, self.flex_helper.ANCHOR_MODE_NAMES[self.flex_helper.anchor_mode]))
            return
        requested = bool(param)
        current_state = self.flex_helper.is_active()
        stretch_pending = self._transition_pending()
        if requested == current_state and not stretch_pending:
            gcmd.respond_info(
                f"Winch flex compensation already {'enabled' if current_state else 'disabled'}.")
            return
        self._wait_for_winch_moves()
        current_pos = list(self.toolhead.get_position())
        previous_motor_positions = self._physical_motor_positions()
        actual = (self.flex_helper.config_valid()
                  and self.flex_helper.set_active(requested))
        if requested and not actual:
            gcmd.respond_info(
                "Unable to enable flex compensation; check winch configuration parameters.")
            return
        extra_msg = ""
        if actual != current_state or stretch_pending:
            try:
                adjustments = self._move_to_flex_state(current_pos, previous_motor_positions)
            except Exception as exc:
                self.flex_helper.set_active(current_state)
                self.set_position(current_pos, "")
                raise gcmd.error(f"Failed to apply flex transition: {exc}")
            if adjustments:
                deltas = ", ".join(
                    f"{name}:{delta:+.6f}" for name, delta in adjustments)
                extra_msg = f" Applied pretension deltas ({deltas})."
        state = "enabled" if actual else "disabled"
        gcmd.respond_info(f"Winch flex compensation {state}.{extra_msg}")

def load_kinematics(toolhead, config):
    return WinchKinematics(toolhead, config)
