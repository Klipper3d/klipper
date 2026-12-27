import os
import sys
import math
import unittest
from unittest.mock import Mock
import configparser

HERE = os.path.abspath(__file__)
TEST_DIR = os.path.dirname(HERE)
ROOT = os.path.dirname(TEST_DIR)
REPO_ROOT = os.path.dirname(ROOT)
KLIPPY_ROOT = os.path.join(REPO_ROOT, 'klippy')
if KLIPPY_ROOT not in sys.path:
    sys.path.insert(0, KLIPPY_ROOT)

import configfile  # noqa: E402
import chelper      # noqa: E402
from stepper import MCU_stepper  # noqa: E402
from kinematics.winch import WinchFlexHelper, WinchKinematics  # noqa: E402


ffi, lib = chelper.get_ffi()


def list_str(values):
    return ', '.join(f"{v:.6f}" for v in values)


def int_list_str(values):
    return ', '.join(str(int(v)) for v in values)


class DummyPrinter:
    def lookup_object(self, name, default=None):
        if default is not None:
            return default
        raise configfile.error("Unknown object '%s'" % (name,))


FOUR_ANCHORS_DEFAULT = (
    (16.4, -1610.98, -131.53),
    (1314.22, 1268.14, -121.28),
    (-1415.73, 707.61, -121.82),
    (0.0, 0.0, 2299.83),
)

FOUR_ANCHORS_PROBLEM = (
    (-1000.0, 1000.0, -121.28),
    (500.0, -500.0, -131.53),
    (-1415.73, 707.61, -121.82),
    (0.0, 0.0, 2299.83),
)

FIVE_ANCHORS_DEFAULT = (
    (16.4, -1610.98, -131.53),
    (1314.22, 128.14, -121.28),
    (-15.73, 1415.61, -121.82),
    (-1211.62, 18.14, -111.18),
    (10.0, -10.0, 2299.83),
)


class WinchFlexHelperTests(unittest.TestCase):
    def build_helper(self, anchors, mover_weight=2.0, spring=20000.0,
                     target=20.0, min_force=None, max_force=None,
                     guy_wires=None, buildup_factor=0.0,
                     mechanical_advantage=None, lines_per_axis=None,
                     attachments=None, algorithm='qp', ignore_pretension=False, anchor_mode='none',
                     spool_flattening=0.0, strained_spool_storage=False,
                     home_tension=None, initial_storage_tension=None,
                     structural_compliance=None, effector_reeving_lengths=None):
        num = len(anchors)
        if attachments is None:
            attachments = [(0.0, 0.0, 0.0)] * num
        if min_force is None:
            min_force = [0.0] * num
        if max_force is None:
            max_force = [120.0] * num
        if mechanical_advantage is None:
            mechanical_advantage = [1] * num
        cfg = configparser.ConfigParser()
        options = {
            'winch_anchor_mode': anchor_mode,
            'winch_mover_weight': f"{mover_weight}",
            'winch_target_force': f"{target}",
            'winch_min_force': list_str(min_force),
            'winch_max_force': list_str(max_force),
            'winch_buildup_factor': f"{buildup_factor}",
            'winch_mechanical_advantage': int_list_str(mechanical_advantage),
            'flex_compensation_algorithm': algorithm,
            'ignore_pretension': str(ignore_pretension),
            'winch_spool_flattening': f"{spool_flattening}",
        }
        if spring is not None:
            options['winch_spring_constant'] = str(spring)
        if strained_spool_storage is not None:
            options['winch_strained_spool_storage'] = str(strained_spool_storage)
        if guy_wires is not None:
            options['winch_guy_wire_lengths'] = list_str(guy_wires)
        if lines_per_axis is not None:
            options['winch_lines_per_axis'] = int_list_str(lines_per_axis)
        if home_tension is not None:
            options['winch_home_tension'] = list_str(home_tension)
        if initial_storage_tension is not None:
            options['winch_initial_storage_tension'] = list_str(initial_storage_tension)
        if effector_reeving_lengths is not None:
            options['winch_effector_reeving_lengths'] = list_str(effector_reeving_lengths)
        if structural_compliance is not None:
            options['winch_structural_compliance'] = list_str(structural_compliance)
        cfg['printer'] = options
        wrapper = configfile.ConfigWrapper(DummyPrinter(), cfg, {}, 'printer')
        return WinchFlexHelper(tuple(anchors), tuple(attachments), wrapper)

    def test_spool_compensation_defaults(self):
        anchors = FOUR_ANCHORS_DEFAULT
        bare = self.build_helper(anchors, spring=None, strained_spool_storage=None)
        self.assertFalse(bare.is_active())
        self.assertFalse(bare.strained_spool_storage)
        self.assertEqual(bare.spool_flattening, 0.)
        known = self.build_helper(anchors, spring="intrinsic 20000", strained_spool_storage=None,
                                  home_tension=[40.] * 4)
        self.assertTrue(known.is_active())
        self.assertTrue(known.strained_spool_storage)
        self.assertTrue(known.is_spool_tracked())
        self.assertEqual(known.initial_storage_tension, [0.] * 4)
        self.assertEqual(known.structural_compliance, [0.] * 4)
        layered = self.build_helper(anchors, spring="intrinsic 20000", buildup_factor=.6,
                                    strained_spool_storage=None)
        self.assertTrue(layered.is_active())
        self.assertFalse(layered.strained_spool_storage)
        explicit_off = self.build_helper(anchors, spring="intrinsic 20000", strained_spool_storage=False)
        self.assertTrue(explicit_off.is_active())
        self.assertFalse(explicit_off.strained_spool_storage)
        legacy = self.build_helper(anchors, spring=20000., strained_spool_storage=None)
        self.assertFalse(legacy.is_active())
        self.assertFalse(legacy.is_spool_tracked())
        legacy_storage = self.build_helper(anchors, spring=20000., strained_spool_storage=True)
        self.assertFalse(legacy_storage.is_active())
        self.assertTrue(legacy_storage.is_spool_tracked())
        self.assertTrue(legacy_storage.set_active(True))
        with self.assertRaisesRegex(configfile.error, "cannot be combined"):
            self.build_helper(anchors, buildup_factor=.6, strained_spool_storage=True)

    def test_tikhonov_without_pretension_still_obeys_physical_force_limits(self):
        anchors = [(0., -1900., -280.), (1900., 0., -280.),
                   (0., 1900., -280.), (-1900., 0., -280.), (0., 0., 1900.)]
        for mass in (.081, 10.):
            helper = self.build_helper(anchors, mover_weight=mass, min_force=[3.]*5,
                max_force=[5.]*5, algorithm='tikhonov', ignore_pretension=True)
            helper.set_active(True)
            distances, flex = helper.calc_arrays((1800., 300., 1800.))
            forces = [-f*20000./d for f,d in zip(flex, distances)]
            self.assertTrue(all(-1e-9 <= force <= 5.+1e-9 for force in forces), forces)

    def test_tikhonov_minimum_is_a_soft_target(self):
        anchors = [(0., -1900., -280.), (1900., 0., -280.),
                   (0., 1900., -280.), (-1900., 0., -280.), (0., 0., 1900.)]
        helper = self.build_helper(anchors, mover_weight=.081, min_force=[3.]*5,
            max_force=[170.]*5, algorithm='tikhonov')
        helper.set_active(True)
        distances, flex = helper.calc_arrays((0., 0., 0.))
        forces = [-f*20000./d for f,d in zip(flex, distances)]
        self.assertGreater(max(3.-f for f in forces), .2)
        self.assertLess(max(3.-f for f in forces), .3)

    def spool_lengths(self, helper, pos):
        distances, flex = helper.calc_arrays(pos)
        lengths = [d + f for d, f in zip(distances, flex)]
        return lengths, distances, flex

    def expected_motor_to_line_pos(self, motor_pos, rotation_distance,
                                   steps_per_rotation, buildup_factor,
                                   mechanical_advantage=1):
        radius = rotation_distance * float(mechanical_advantage) / (2.0 * math.pi)
        steps_per_mm = steps_per_rotation / rotation_distance
        k2 = -float(buildup_factor) * float(mechanical_advantage)
        if abs(k2) <= 1.0e-12 or steps_per_mm <= 0.0:
            return motor_pos
        k0 = 2.0 * steps_per_mm * radius / k2
        motor_steps = motor_pos * steps_per_mm
        term = motor_steps / k0 + radius
        return ((term * term) - (radius * radius)) / k2

    def test_hp5_force_balance_and_flex_forward_round_trip(self):
        anchors = [(0., -1900., -280.), (1900., 0., -280.),
                   (0., 1900., -280.), (-1900., 0., -280.), (0., 0., 1900.)]
        strands = [2, 2, 2, 2, 4]
        for ma in ([1]*5, [2, 2, 2, 2, 4]):
            guy = [429.1]*4 + [352.3]
            helper = self.build_helper(anchors, mover_weight=.081,
                mechanical_advantage=ma, lines_per_axis=strands, guy_wires=guy,
                min_force=[3. if ma[0] == 1 else 10.]*5)
            helper.set_active(True)
            steppers = [ffi.gc(lib.winch_stepper_alloc(helper.ptr, i), lib.free) for i in range(5)]
            for pos in ((0., 0., 0.), (300., -200., 50.), (-400., 350., 400.)):
                distances, flex = helper.calc_arrays(pos)
                forces = [-f * 20000. * u*u*n / (d*u+y)
                          for f, d, u, n, y in zip(flex, distances, ma, strands, guy)]
                residual, _ = self.wrench_residual(anchors, [(0.,0.,0.)]*5,
                    pos, forces, distances, .081*9.81)
                # This firmware minimizes ridge-regularized force error rather
                # than enforcing exact equilibrium. Check its KKT conditions.
                minimum = 3. if ma[0] == 1 else 10.
                for anchor, distance, force in zip(anchors, distances, forces):
                    gradient = sum((anchor[j]-pos[j])/distance * residual[j] for j in range(3)) + 1e-3*force
                    if force > minimum + 1e-5:
                        self.assertLess(abs(gradient), .003)
                    else:
                        self.assertGreaterEqual(gradient, -.003)
                self.assertTrue(all(force > 0 for force in forces))
                motor = ffi.new('double[]', [lib.itersolve_calc_position_from_coord(stp, *pos) for stp in steppers])
                out, cost, iters = ffi.new('double[3]'), ffi.new('double[1]'), ffi.new('int[1]')
                ok = lib.winch_forward_solve(helper.ptr, motor, ffi.new('double[3]', [0.,0.,0.]),
                    .001, .001, 3, 30, out, cost, iters)
                self.assertTrue(ok)
                for actual, wanted in zip(out, pos):
                    self.assertAlmostEqual(actual, wanted, delta=.01)

    def test_forward_uses_gravity_and_near_planar_range_information(self):
        for height in (1900., .01, 0.):
            anchors = [(0.,-1900.,0.), (1900.,0.,0.), (0.,1900.,0.),
                       (-1900.,0.,0.), (0.,0.,height)]
            helper = self.build_helper(anchors, buildup_factor=0.)
            helper.set_active(False)
            steppers = [ffi.gc(lib.winch_stepper_alloc(helper.ptr, i), lib.free) for i in range(5)]
            pos = (10., 20., 100.)
            motor = ffi.new('double[]', [lib.itersolve_calc_position_from_coord(stp, *pos) for stp in steppers])
            out, cost, iters = ffi.new('double[3]'), ffi.new('double[1]'), ffi.new('int[1]')
            ok = lib.winch_forward_solve(helper.ptr, motor, ffi.new('double[3]', [0.,0.,0.]),
                .001, .001, 3, 30, out, cost, iters)
            self.assertTrue(ok)
            wanted_pos = pos if height else (10.,20.,-100.)
            for actual, wanted in zip(out, wanted_pos):
                self.assertAlmostEqual(actual, wanted, delta=.01)

    def test_cube_corner_mode_and_move_checks(self):
        anchors = [(1000.,-1000.,1900.),(1000.,1000.,1900.),(-1000.,1000.,1900.),(-1000.,-1000.,1900.),
                   (1000.,-1000.,-280.),(1000.,1000.,-280.),(-1000.,1000.,-280.),(-1000.,-1000.,-280.)]
        with self.assertRaises(configfile.error):
            self.build_helper(anchors[:4], anchor_mode='cube_corner')
        helper = self.build_helper(anchors, anchor_mode='cube_corner')
        kin = WinchKinematics.__new__(WinchKinematics)
        kin.flex_helper = helper
        class Move:
            def __init__(self, position): self.end_pos = position
            def move_error(self, message): return ValueError(message)
        for position in ((0.,0.,0.), (1000.,1000.,1900.), (0.,0.,-1500.)):
            kin.check_move(Move(position))
        for position in ((1001.,0.,0.), (0.,0.,2000.), (0.,1100.,-1500.)):
            with self.assertRaises(ValueError): kin.check_move(Move(position))
        helper.set_anchor_mode(0)
        kin.check_move(Move((10000.,10000.,10000.)))
        class Toolhead:
            def __init__(self, fileoutput):
                self.mcu = Mock(**{'is_fileoutput.return_value': fileoutput})
                self.flush_step_generation = Mock()
            def wait_moves(self): pass
        class Command:
            def get_int(self, key, default=None, **kwargs): return 3 if key=='A' else default
            def respond_info(self, message): self.response=message
        # Only file output flushes queued steps before the change.
        for fileoutput in (False, True):
            kin.toolhead=Toolhead(fileoutput)
            command=Command()
            kin.cmd_M666(command)
            self.assertEqual(helper.anchor_mode, 3)
            self.assertEqual(kin.toolhead.flush_step_generation.called, fileoutput)
        self.assertIn('cube_corner', command.response)
        with self.assertRaises(ValueError): helper.set_anchor_mode(4)

    def test_last_top_lower_prism_and_all_top_no_height_limit(self):
        helper = self.build_helper(FOUR_ANCHORS_DEFAULT, anchor_mode='last_on_top')
        self.assertTrue(helper.is_reachable((0.,0.,-1000.)))
        self.assertFalse(helper.is_reachable((0.,0.,3000.)))
        anchors = [(1000.,-1000.,1900.),(1000.,1000.,1900.),(-1000.,1000.,1900.),(-1000.,-1000.,1900.)]
        helper = self.build_helper(anchors, anchor_mode='all_on_top')
        self.assertTrue(helper.is_reachable((0.,0.,3000.)))
        for pos in ((1100.,0.,0.),(-1100.,0.,0.),(0.,1100.,0.),(0.,-1100.,0.)):
            self.assertFalse(helper.is_reachable(pos))

    def test_disabled_flex_matches_geometry(self):
        helper = self.build_helper(FOUR_ANCHORS_DEFAULT,
                                   mover_weight=0.0,
                                   spring=0.0,
                                   target=0.0)
        self.assertFalse(helper.enabled)
        ptr = helper.get_ptr()
        self.assertTrue(ptr)
        stepper = ffi.gc(lib.winch_stepper_alloc(ptr, 0), lib.free)
        dist = lib.itersolve_calc_position_from_coord(stepper, 0.0, 0.0, 0.0)
        expected = 0.0
        self.assertAlmostEqual(dist, expected, places=6)
        for pos in ((0.0, 0.0, 0.0), (100.0, -50.0, 10.0), (-200.0, 150.0, 75.0)):
            lengths, distances, flex = self.spool_lengths(helper, pos)
            for d, f, l in zip(distances, flex, lengths):
                self.assertAlmostEqual(f, 0.0, places=9)
                self.assertAlmostEqual(l, d, places=9)

    def test_parallel_lines_share_flex(self):
        single = self.build_helper(FOUR_ANCHORS_DEFAULT, mechanical_advantage=[2, 2, 2, 4],
                                   min_force=[10.0] * 4)
        shared = self.build_helper(FOUR_ANCHORS_DEFAULT, mechanical_advantage=[2, 2, 2, 4],
                                   min_force=[10.0] * 4,
                                   lines_per_axis=[2, 2, 2, 3])
        single.set_active(True)
        shared.set_active(True)
        for pos in ((0.0, 0.0, 0.0), (300.0, -200.0, 50.0)):
            _, _, flex_single = self.spool_lengths(single, pos)
            _, _, flex_shared = self.spool_lengths(shared, pos)
            for f1, fn, n in zip(flex_single, flex_shared, (2, 2, 2, 3)):
                self.assertNotAlmostEqual(f1, 0.0, places=3)
                self.assertAlmostEqual(fn, f1 / n, places=9)

    def test_flex_reels_the_elastic_stretch_of_each_line(self):
        force = 20.0
        spring = 20000.0
        mechanical_advantage = (1, 2, 2, 4)
        lines_per_axis = (1, 2, 2, 3)
        guy_wires = (100.0, 200.0, 300.0, 400.0)
        helper = self.build_helper(
            FOUR_ANCHORS_DEFAULT, spring=spring,
            min_force=[force] * 4, max_force=[force] * 4,
            mechanical_advantage=mechanical_advantage,
            lines_per_axis=lines_per_axis, guy_wires=guy_wires)
        helper.set_active(True)
        for pos in ((0.0, 0.0, 0.0), (300.0, -200.0, 50.0)):
            distances, flex = helper.calc_arrays(pos)
            for distance, offset, ma, n, guy in zip(
                    distances, flex, mechanical_advantage,
                    lines_per_axis, guy_wires):
                reeled_line = -offset * ma
                strain = reeled_line / (distance * ma + guy)
                self.assertAlmostEqual(strain * spring, force / (ma * n),
                                       places=9)

    def test_effector_reeving_adds_elastic_length_per_parallel_path(self):
        lengths = [85.512, 41., 0., 10.]
        ma, n = [2, 1, 2, 4], [2, 2, 1, 3]
        force, home, ea = 20., 4., 20000.
        settings = dict(
            spring=ea, min_force=[force] * 4, max_force=[force] * 4,
            mechanical_advantage=ma, lines_per_axis=n, home_tension=[home] * 4)
        bare = self.build_helper(FOUR_ANCHORS_DEFAULT, **settings)
        extra = self.build_helper(FOUR_ANCHORS_DEFAULT,
                                  effector_reeving_lengths=lengths, **settings)
        self.assertEqual(bare.effector_reeving_lengths, [0.] * 4)
        self.assertEqual(extra.effector_reeving_lengths, lengths)
        bare.set_active(True)
        extra.set_active(True)
        for pos in ((0., 0., 0.), (300., -200., 50.)):
            d0, c0 = bare.calc_arrays(pos)
            d1, c1 = extra.calc_arrays(pos)
            self.assertEqual(tuple(d1), tuple(d0))
            for i, length in enumerate(lengths):
                expected = (home - force) * length / (ea * ma[i]**2 * n[i])
                self.assertAlmostEqual(c1[i] - c0[i], expected, places=10)
        before = extra.calc_arrays((0., 0., 0.))
        for bad in (-1., float('nan'), float('inf')):
            values = [1., 2., bad, 3.]
            with self.assertRaises(configfile.error):
                self.build_helper(FOUR_ANCHORS_DEFAULT, effector_reeving_lengths=values)
            self.assertFalse(lib.winch_flex_set_effector_reeving_lengths(
                extra.ptr, ffi.new("double[]", values)))
            self.assertEqual(extra.calc_arrays((0., 0., 0.)), before)

    def test_spool_storage_pays_out_strained_flattened_line(self):
        force, spring, radius = 20.0, 20000.0, 30.0
        ma, n, guy = (2, 2, 2, 4), (2, 2, 2, 3), (528.3, 528.3, 528.3, 398.9)
        kwargs = dict(spring=spring, min_force=[force] * 4, max_force=[force] * 4,
                      mechanical_advantage=ma, lines_per_axis=n, guy_wires=guy)
        plain_preloaded = self.build_helper(
            FOUR_ANCHORS_DEFAULT, home_tension=[force] * 4, **kwargs)
        stored_preloaded = self.build_helper(
            FOUR_ANCHORS_DEFAULT, spool_flattening=.015,
            strained_spool_storage=True, home_tension=[force] * 4,
            initial_storage_tension=[force] * 4, **kwargs)
        # Deliberate G5 != S6 regression: home_tension=20 N (G5) while initial_storage_tension omitted -> default 0 N (S6)!
        stored_decoupled_default = self.build_helper(
            FOUR_ANCHORS_DEFAULT, spool_flattening=.015,
            strained_spool_storage=True, home_tension=[force] * 4, **kwargs)
        plain_zero = self.build_helper(FOUR_ANCHORS_DEFAULT, **kwargs)
        stored_zero = self.build_helper(
            FOUR_ANCHORS_DEFAULT, spool_flattening=.015,
            strained_spool_storage=True, **kwargs)
        for helper in (plain_preloaded, stored_preloaded, stored_decoupled_default, plain_zero, stored_zero):
            helper.set_active(True)
            for i, u in enumerate(ma):
                helper.set_spool_params(i, 2. * math.pi * radius / u, 3200.)
        home_d = [math.sqrt(sum(c * c for c in g)) for g in FOUR_ANCHORS_DEFAULT]
        for pos in ((0.0, 0.0, 0.0), (300.0, -200.0, 50.0), (-500., 400., 600.)):
            distances, flex_pre = plain_preloaded.calc_arrays(pos)
            _, stored_pre_flex = stored_preloaded.calc_arrays(pos)
            _, stored_dec_flex = stored_decoupled_default.calc_arrays(pos)
            _, flex_zero = plain_zero.calc_arrays(pos)
            _, stored_zero_flex = stored_zero.calc_arrays(pos)
            for i, (d_pre, d_dec, f_pre, d_zero, f_zero, g0) in enumerate(zip(
                    stored_pre_flex, stored_dec_flex, flex_pre, stored_zero_flex, flex_zero, home_d)):
                tension = force / (ma[i] * n[i])
                sink = .015 * tension / radius ** 2
                payout_factor = (1. + tension / spring) / (1. - sink)
                rest_pre = distances[i] - g0 + f_pre
                self.assertAlmostEqual(rest_pre + d_pre - f_pre, rest_pre * payout_factor, places=9)
                # With home_tension=force (G5) and omitted initial_storage_tension (default 0 N, S6),
                # elastic stretch still uses f_pre while unwind draws rho_init=1 (0 storage on unwind).
                expected_dec_factor = 1.0 if rest_pre >= 0. else payout_factor
                self.assertAlmostEqual(rest_pre + d_dec - f_pre, rest_pre * expected_dec_factor, places=9)
                # Under S6 with home_tension=0 and initial_storage_tension=0, unwinding (>0) draws rho_init=1.
                rest_zero = distances[i] - g0 + f_zero
                expected_zero_factor = 1.0 if rest_zero >= 0. else payout_factor
                self.assertAlmostEqual(rest_zero + d_zero - f_zero, rest_zero * expected_zero_factor, places=9)
        steppers = [ffi.gc(lib.winch_stepper_alloc(stored_preloaded.ptr, i), lib.free) for i in range(4)]
        for pos in ((300.0, -200.0, 50.0), (-500., 400., 600.)):
            motor = ffi.new('double[]', [lib.itersolve_calc_position_from_coord(stp, *pos) for stp in steppers])
            out, cost, iters = ffi.new('double[3]'), ffi.new('double[1]'), ffi.new('int[1]')
            self.assertTrue(lib.winch_forward_solve(stored_preloaded.ptr, motor, ffi.new('double[3]', [0., 0., 0.]),
                .001, .001, 3, 30, out, cost, iters))
            for actual, wanted in zip(out, pos):
                self.assertAlmostEqual(actual, wanted, delta=.01)
        for options in (dict(buildup_factor=.007, spool_flattening=.015),
                        dict(buildup_factor=.007, strained_spool_storage=True),
                        dict(spool_flattening=float('nan')),
                        dict(spring=0., strained_spool_storage=True),
                        dict(spring=float('inf'), spool_flattening=.015),
                        dict(initial_storage_tension=[-1.0] * 4),
                        dict(initial_storage_tension=[float('nan')] * 4)):
            with self.assertRaises(configfile.error):
                self.build_helper(FOUR_ANCHORS_DEFAULT, **options)

    def tuned_helper(self, active=True):
        ma, n = (2, 2, 2, 4), (2, 2, 2, 3)
        helper = self.build_helper(
            FOUR_ANCHORS_DEFAULT, mover_weight=2.0, min_force=[10.0] * 4,
            max_force=[120.0] * 4, mechanical_advantage=ma, lines_per_axis=n,
            strained_spool_storage=True)
        helper.set_active(active)
        turn = [2. * math.pi * 30. / u for u in ma]
        for i, distance in enumerate(turn):
            helper.set_spool_params(i, distance, 3200.)
        homing = ffi.gc(lib.winch_homing_alloc(helper.ptr, turn), lib.winch_homing_free)
        torque = ffi.new('double[]', 4)
        # The search winds every line in by one and a half motor turns
        for k in range(31):
            lib.winch_homing_tick(homing, [-.05 * k] * 4, 1, torque)
        return helper, homing, turn

    def finish(self, homing):
        pos, error = ffi.new('double[3]'), ffi.new('double[1]')
        lib.winch_homing_finish(homing, pos, error, ffi.new('double[]', 4))

    def test_homing_tunes_the_strain_storage_until_rope_of_unknown_history_pays_out(self):
        helper, homing, turn = self.tuned_helper()
        # The lines are wound anew, so the old history is gone and unknown
        self.assertTrue(helper.is_uncertain())
        for i in range(4):
            enc, rest, coils = helper.get_spool_summary(i)
            self.assertGreater(coils, 0)
            # Rope wound at a known pull: the drum holds less rest length than its turns suggest
            self.assertLess(-rest, -enc)
            self.assertAlmostEqual(enc, -1.5 * turn[i], delta=.2 * turn[i])
        self.finish(homing)
        self.assertFalse(helper.is_uncertain())
        helper.rebase_pose([0., 0., 0.])
        helper.end_tuning(True)
        self.assertFalse(helper.is_uncertain())
        # Moves within the rope that homing wound are known; A pays out about 50 mm
        helper.commit_pose([0., 50., 0.])
        helper.commit_pose([0., 0., 0.])
        self.assertFalse(helper.is_uncertain())
        # A pays out 200 mm, more than the 140 mm homing wound
        helper.commit_pose([0., 200., 0.])
        self.assertTrue(helper.is_uncertain())

    def test_until_g28_ends_the_tuning_may_let_the_lines_out_further(self):
        helper, homing, _ = self.tuned_helper()
        self.assertFalse(helper.is_tuning())
        self.finish(homing)
        self.assertTrue(helper.is_tuning())
        helper.rebase_pose([0., 0., 0.])
        # A tuning lift: A pays out 200 mm, beyond what the search wound, and
        # winds in again at a known pull
        helper.commit_pose([0., 200., 0.])
        helper.commit_pose([0., 0., 0.])
        helper.end_tuning(True)
        self.assertFalse(helper.is_tuning())
        self.assertFalse(helper.is_uncertain())
        helper.commit_pose([0., 200., 0.])
        helper.commit_pose([0., 0., 0.])
        self.assertFalse(helper.is_uncertain())
        helper.commit_pose([0., 260., 0.])
        self.assertTrue(helper.is_uncertain())

    def test_a_failure_after_the_search_leaves_the_strain_storage_uncertain(self):
        helper, homing, _ = self.tuned_helper()
        self.finish(homing)
        helper.end_tuning(False)
        self.assertTrue(helper.is_uncertain())
        helper, homing, _ = self.tuned_helper()
        self.finish(homing)
        helper.end_tuning(True)
        self.assertFalse(helper.is_uncertain())

    def test_once_reset_to_the_baseline_all_rope_is_known(self):
        helper, homing, _ = self.tuned_helper()
        self.finish(homing)
        helper.end_tuning(True)
        helper.reset_physics_state()
        helper.commit_pose([0., 200., 0.])
        self.assertFalse(helper.is_uncertain())

    def test_without_compensation_homing_leaves_the_history_uncertain(self):
        helper, homing, _ = self.tuned_helper(active=False)
        helper.reset_physics_state()
        self.finish(homing)
        self.assertTrue(helper.is_uncertain())
        for i in range(4):
            self.assertEqual(helper.get_spool_summary(i)[2], 0)

    def test_spool_timeline_flush_speculative_and_lifecycle_invariants(self):
        radius, steps_per_rev = 30.0, 3200.0
        ma, n = (2, 2, 2, 4), (2, 2, 2, 3)
        guy = (528.3, 528.3, 528.3, 398.9)
        helper = self.build_helper(
            FOUR_ANCHORS_DEFAULT, spring=18000.0, mover_weight=2.0,
            min_force=[12.0] * 4, max_force=[120.0] * 4,
            mechanical_advantage=ma, lines_per_axis=n, guy_wires=guy,
            spool_flattening=.030, strained_spool_storage=True,
            home_tension=[35.0] * 4, initial_storage_tension=[15.0] * 4)
        helper.set_active(True)
        for i, u in enumerate(ma):
            helper.set_spool_params(i, 2. * math.pi * radius / u, steps_per_rev)
        # Startup initializes storage history as uncertain (advisory, non-blocking) even with default S6=0.
        self.assertTrue(helper.is_uncertain())
        helper_default_s6 = self.build_helper(
            FOUR_ANCHORS_DEFAULT, spring=18000.0, mover_weight=2.0,
            min_force=[12.0] * 4, max_force=[120.0] * 4,
            mechanical_advantage=ma, lines_per_axis=n, guy_wires=guy,
            spool_flattening=.030, strained_spool_storage=True,
            home_tension=[35.0] * 4)
        helper_default_s6.set_active(True)
        for i, u in enumerate(ma):
            helper_default_s6.set_spool_params(i, 2. * math.pi * radius / u, steps_per_rev)
        self.assertTrue(helper_default_s6.is_uncertain())
        steppers = [ffi.gc(lib.winch_stepper_alloc(helper.ptr, i), lib.free) for i in range(4)]

        # Build a trapq trajectory with multi-segment reversals & varying tensions.
        tq = ffi.gc(lib.trapq_alloc(), lib.trapq_free)
        waypoints = [
            (0.0, 0.0, 0.0),
            (350.0, -280.0, 120.0),
            (-320.0, 340.0, 260.0),
            (220.0, 180.0, 90.0),
            (0.0, 0.0, 0.0),
        ]
        t_cur = 1.0
        for p0, p1 in zip(waypoints[:-1], waypoints[1:]):
            dx, dy, dz = p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2]
            dist = math.sqrt(dx * dx + dy * dy + dz * dz)
            cruise_v = 200.0
            dur = dist / cruise_v
            lib.trapq_append(tq, t_cur, 0.0, dur, 0.0,
                             p0[0], p0[1], p0[2],
                             dx / dist, dy / dist, dz / dist,
                             cruise_v, cruise_v, 0.0)
            t_cur += dur

        # Exercise real C trapq + steppersyncmgr + itersolve step generation across split flushes.
        ssm = ffi.gc(lib.steppersyncmgr_alloc(), lib.steppersyncmgr_free)
        ss = lib.steppersyncmgr_alloc_steppersync(ssm)
        lib.steppersync_set_time(ss, 0., 1_000_000.)
        for idx, stp in enumerate(steppers):
            lib.itersolve_set_trapq(stp, tq, 2. * math.pi * radius / (ma[idx] * steps_per_rev))
            lib.itersolve_set_position(stp, 0., 0., 0.)
            se = lib.steppersync_alloc_syncemitter(ss, f"s{idx}".encode(), 1)
            lib.syncemitter_set_stepper_kinematics(se, stp)

        # Flush half first (mid-trajectory) to test incremental timeline horizon & speculative non-mutation.
        before_spec = [helper.get_spool_summary(i) for i in range(4)]
        _ = helper.calc_arrays((200.0, -100.0, 80.0))
        _ = [lib.itersolve_calc_position_from_coord(s, -250.0, 250.0, 150.0) for s in steppers]
        after_spec = [helper.get_spool_summary(i) for i in range(4)]
        self.assertEqual(before_spec, after_spec)

        mid_t = 0.5 * (1.0 + t_cur)
        helper.prepare_flush(tq, mid_t, 0.0)
        self.assertEqual(lib.steppersyncmgr_gen_steps(ssm, max(0., mid_t - 0.2), mid_t, 0.0), ffi.NULL)
        # Speculative query after mid-flush must NOT mutate state and must match direct midpoint evaluation.
        mid_summary = [helper.get_spool_summary(i) for i in range(4)]
        q_pose = (300.0, 100.0, 150.0)
        q_dist, q_flex = helper.calc_arrays(q_pose)
        orig_dist, _ = helper.calc_arrays((0.0, 0.0, 0.0))
        q_spec = [lib.itersolve_calc_position_from_coord(s, *q_pose) for s in steppers]
        self.assertEqual(mid_summary, [helper.get_spool_summary(i) for i in range(4)])
        for idx, (got_q, d, fl, o) in enumerate(zip(q_spec, q_dist, q_flex, orig_dist)):
            self.assertAlmostEqual(got_q, d - o + fl, places=9)

        # Flush rest of trajectory and verify stepgen commanded_pos agrees with timeline & forward solve recovers (0,0,0).
        helper.prepare_flush(tq, t_cur + 0.5, 0.0)
        self.assertEqual(lib.steppersyncmgr_gen_steps(ssm, t_cur + 0.25, t_cur + 0.5, 0.0), ffi.NULL)
        stepgen_pos = [lib.itersolve_get_commanded_pos(s) for s in steppers]
        motor_at_end = ffi.new('double[]', [
            lib.itersolve_calc_position_from_coord(s, *waypoints[-1]) for s in steppers])
        for sg, m_end, u in zip(stepgen_pos, motor_at_end, ma):
            self.assertAlmostEqual(sg, m_end, delta=2. * math.pi * radius / (u * steps_per_rev) + 1e-6)
        out_pos, out_cost, out_iters = ffi.new('double[3]'), ffi.new('double[1]'), ffi.new('int[1]')
        ok = lib.winch_forward_solve(
            helper.ptr, motor_at_end, ffi.new('double[3]', [50., 50., 50.]),
            1e-3, 1e-3, 3, 30, out_pos, out_cost, out_iters)
        self.assertTrue(ok)
        for c in out_pos:
            self.assertAlmostEqual(c, 0.0, delta=0.01)

        # Halted homing checkpoint & reconciliation vs G92 coil preservation vs shutdown rollback.
        helper.save_checkpoint(t_cur)
        chk = [helper.get_spool_summary(i, use_checkpoint=True) for i in range(4)]
        helper.commit_pose((300.0, -250.0, 100.0))
        self.assertNotEqual([helper.get_spool_summary(i) for i in range(4)], chk)
        # Simulates homing calc_position(use_checkpoint=True) solving relative to checkpoint, then reconciling haltpos.
        helper.reconcile_pose((120.0, -90.0, 40.0), from_checkpoint=True)
        reconciled = [helper.get_spool_summary(i) for i in range(4)]
        # Non-homing set_position preserves coils (G92 itself only adjusts base_position).
        kin = WinchKinematics.__new__(WinchKinematics)
        kin.flex_helper = helper
        kin._homing_in_progress = False
        kin._last_forward = None
        kin.steppers = []
        kin.set_position([120.0, -90.0, 40.0], "")
        self.assertEqual([helper.get_spool_summary(i) for i in range(4)], reconciled)

        # Ordinary WinchKinematics.home (G28 / homing) rebases software coordinates WITHOUT resetting
        # drum winding history or clearing sticky uncertainty; only WINCH_RESET_SPOOL_HISTORY resets!
        kin.toolhead = Mock()
        kin.toolhead.print_time = 0.0
        kin.toolhead.get_last_move_time.return_value = 0.0
        homing_state = Mock()
        homing_state.set_homed_position.side_effect = lambda pos: kin.set_position(pos, "xyz")
        pre_home = [helper.get_spool_summary(i) for i in range(4)]
        pre_home_deficits = [r - e for e, r, _ in pre_home]
        pre_home_counts = [c for _, _, c in pre_home]
        helper.set_uncertain(True)
        kin.home(homing_state)
        self.assertEqual([helper.get_spool_summary(i)[2] for i in range(4)], pre_home_counts)
        for (e, r, _), df in zip([helper.get_spool_summary(i) for i in range(4)], pre_home_deficits):
            self.assertAlmostEqual(r - e, df, places=9)
        self.assertTrue(helper.is_uncertain())
        kin.toolhead.get_position.return_value = (0.0, 0.0, 0.0)
        kin.cmd_WINCH_RESET_SPOOL_HISTORY(Mock())
        self.assertFalse(helper.is_uncertain())
        self.assertEqual([helper.get_spool_summary(i) for i in range(4)], [(0.0, 0.0, 0)] * 4)

        # Standalone SET_KINEMATIC_POSITION (homing_axes="xyz" outside homing) rebases enc/rest
        # WITHOUT wiping coils or losing rest_mm - enc_mm deficit; WINCH_RESET_SPOOL_HISTORY resets.
        helper.commit_pose((0.0, 0.0, 300.0))
        helper.commit_pose((0.0, 0.0, 120.0))
        pre_rebase = [helper.get_spool_summary(i) for i in range(4)]
        pre_deficits = [r - e for e, r, _ in pre_rebase]
        pre_counts = [c for _, _, c in pre_rebase]
        self.assertGreater(max(pre_counts), 0)
        kin.set_position([120.0, -90.0, 40.0], "xyz")
        self.assertEqual([helper.get_spool_summary(i)[2] for i in range(4)], pre_counts)
        for idx, ((e, r, _), df) in enumerate(zip(
                [helper.get_spool_summary(i) for i in range(4)], pre_deficits)):
            self.assertAlmostEqual(r - e, df, places=9)
        helper.commit_pose((120.0, -90.0, 40.0))
        self.assertEqual([helper.get_spool_summary(i)[2] for i in range(4)], pre_counts)
        gcmd_rst = Mock()
        kin.toolhead.get_position.return_value = (120.0, -90.0, 40.0)
        kin.cmd_WINCH_RESET_SPOOL_HISTORY(gcmd_rst)
        self.assertEqual([helper.get_spool_summary(i)[2] for i in range(4)], [0] * 4)
        kin.set_position([0.0, 0.0, 0.0], "xyz")
        for e, r, c in [helper.get_spool_summary(i) for i in range(4)]:
            self.assertAlmostEqual(e, r, places=12)
            self.assertEqual(c, 0)
        kin.toolhead.get_position.return_value = (0.0, 0.0, 0.0)
        kin.cmd_WINCH_RESET_SPOOL_HISTORY(Mock())
        self.assertEqual([helper.get_spool_summary(i) for i in range(4)], [(0.0, 0.0, 0)] * 4)

        # M666 F0 -> F1 with real float print_time preserves coils & keeps pre-existing uncertainty sticky.
        self.assertEqual(helper.get_spool_summary(3)[2], 0)
        pose_paused = (-250.0, -200.0, 100.0)
        helper.commit_pose(pose_paused)
        max_coils_before = max(helper.get_spool_summary(i)[2] for i in range(4))
        self.assertGreater(max_coils_before, 0)
        summary_before_f0 = [helper.get_spool_summary(i) for i in range(4)]
        kin.toolhead, kin.stepper_enable, kin.force_move = Mock(), Mock(), Mock()
        kin.toolhead.get_position.return_value = pose_paused
        kin.toolhead.print_time = 10.0
        kin.pretension_speed, kin.pretension_accel, kin.pretension_min_delta = 5., 1., 1e-4
        kin.steppers = []
        for idx, u in enumerate(ma):
            st = MCU_stepper.__new__(MCU_stepper)
            st._name = 'stepper_' + chr(ord('a') + idx)
            st._step_dist, st._mcu_position_offset = 2. * math.pi * radius / (u * steps_per_rev), 0.
            st._stepper_kinematics = steppers[idx]
            kin.steppers.append(st)
        kin._raw_stepper_kins = list(steppers)
        kin.set_position(pose_paused, "")
        for mode in (0, 1):
            gcmd = Mock()
            gcmd.get_int.side_effect = lambda key, *args, **kwargs: mode if key == 'F' else None
            kin.cmd_M666(gcmd)
        self.assertEqual([helper.get_spool_summary(i) for i in range(4)], summary_before_f0)
        q_after = [lib.itersolve_calc_position_from_coord(s, 100.0, 100.0, 80.0) for s in steppers]
        self.assertNotEqual(q_after, [lib.itersolve_calc_position_from_coord(s, 0., 0., 0.) for s in steppers])

        # Reconciling finite motor endpoints MUST NOT clear previously accumulated uncertainty;
        # non-finite endpoints MUST set uncertainty; discard_after_ex MUST preserve sticky uncertainty.
        helper.set_uncertain(True)
        helper.reconcile_motor_positions([0.0] * 4, (0.0, 0.0, 0.0), from_checkpoint=False)
        self.assertTrue(helper.is_uncertain())
        kin.cmd_WINCH_RESET_SPOOL_HISTORY(Mock())
        self.assertFalse(helper.is_uncertain())
        # Checkpoint restoration from an older certain snapshot MUST preserve subsequent uncertainty.
        helper.commit_pose((200.0, -150.0, 80.0))
        helper.save_checkpoint(t_cur + 1.0)
        helper.commit_pose((280.0, -200.0, 120.0))
        helper.set_uncertain(True)
        helper.reconcile_pose((120.0, -90.0, 40.0), from_checkpoint=True)
        self.assertTrue(helper.is_uncertain())
        kin.cmd_WINCH_RESET_SPOOL_HISTORY(Mock())
        self.assertFalse(helper.is_uncertain())
        helper.commit_pose((200.0, -150.0, 80.0))
        helper.save_checkpoint(t_cur + 2.0)
        helper.set_uncertain(True)
        helper.reconcile_motor_positions([0.0] * 4, (0.0, 0.0, 0.0), from_checkpoint=True)
        self.assertTrue(helper.is_uncertain())
        kin.cmd_WINCH_RESET_SPOOL_HISTORY(Mock())
        self.assertFalse(helper.is_uncertain())
        helper.reconcile_motor_positions([float('nan'), 0.0, 0.0, 0.0], (0.0, 0.0, 0.0), from_checkpoint=False)
        self.assertTrue(helper.is_uncertain())
        helper.discard_after_ex(None, 0.0, mark_uncertain=False)
        self.assertTrue(helper.is_uncertain())
        kin.cmd_WINCH_RESET_SPOOL_HISTORY(Mock())
        self.assertFalse(helper.is_uncertain())

        # Moving under M666 F0 MUST continue tracking physical coils and feed cleanly into F1.
        kin.toolhead.get_position.return_value = (150.0, 150.0, 220.0)
        gcmd_f0 = Mock()
        gcmd_f0.get_int.side_effect = lambda key, *args, **kwargs: 0 if key == 'F' else None
        kin.cmd_M666(gcmd_f0)
        helper.commit_pose((0.0, 0.0, 350.0))
        self.assertGreater(helper.get_spool_summary(3)[2], 0)
        self.assertTrue(helper.is_spool_tracked())
        kin.toolhead.get_position.return_value = (0.0, 0.0, 350.0)
        for idx, st in enumerate(kin.steppers):
            st.set_position((0.0, 0.0, 350.0))
        gcmd_f1 = Mock()
        gcmd_f1.get_int.side_effect = lambda key, *args, **kwargs: 1 if key == 'F' else None
        kin.cmd_M666(gcmd_f1)
        self.assertGreater(helper.get_spool_summary(3)[2], 0)
        self.assertLess(helper.get_spool_summary(3)[0], helper.get_spool_summary(3)[1])

        # Shutdown sets HP_PHYSICS_FLAG_UNCERTAIN and clears homing flag; ordinary home() keeps it sticky;
        # WINCH_RESET_SPOOL_HISTORY clears it.
        kin._homing_in_progress = True
        kin.printer = Mock()
        kin.printer.lookup_object.return_value = None
        kin.axes_min = kin.axes_max = (0.0, 0.0, 0.0)
        kin._on_shutdown()
        self.assertFalse(kin._homing_in_progress)
        status_shut = kin.get_status(0.0)['spool_history']
        self.assertTrue(status_shut['uncertain'])
        self.assertTrue(status_shut['tracked'])
        kin.home(homing_state)
        self.assertTrue(kin.get_status(0.0)['spool_history']['uncertain'])
        kin.cmd_WINCH_RESET_SPOOL_HISTORY(Mock())
        self.assertFalse(kin.get_status(0.0)['spool_history']['uncertain'])

        helper.set_active(True)
        kin.toolhead.get_last_move_time.return_value = 2.0
        kin.home(homing_state)
        kin._on_homing_move_begin(None)
        self.assertTrue(kin._homing_in_progress)
        helper.commit_pose((250.0, -180.0, 90.0))
        kin.set_position([120.0, -90.0, 45.0], "")  # movepos reconciled + checkpoint updated
        self.assertAlmostEqual(helper.get_spool_summary(0, use_checkpoint=True)[0],
                               helper.get_spool_summary(0, use_checkpoint=False)[0], places=9)
        kin._on_homing_move_end(None)
        self.assertFalse(kin._homing_in_progress)

        # Batch mode (can_pause=False, clear_history_time=0.0) bounds timeline growth cleanly.
        tq_long = ffi.gc(lib.trapq_alloc(), lib.trapq_free)
        t_pos = 0.0
        p_cur = (0.0, 0.0, 0.0)
        for step_k in range(100):
            p_next = (150.0 if (step_k % 2 == 0) else -150.0, 80.0, 50.0 + step_k)
            dx, dy, dz = p_next[0] - p_cur[0], p_next[1] - p_cur[1], p_next[2] - p_cur[2]
            d = math.sqrt(dx * dx + dy * dy + dz * dz)
            dur = d / 100.0
            lib.trapq_append(tq_long, t_pos, 0.0, dur, 0.0, p_cur[0], p_cur[1], p_cur[2],
                             dx / d, dy / d, dz / d, 100.0, 100.0, 0.0)
            t_pos += dur
            p_cur = p_next
        kin.motion_queuing = Mock(can_pause=False, kin_flush_delay=0.001, clear_history_time=0.0)
        kin.toolhead.get_trapq.return_value = tq_long
        kin._on_flush(0.0, t_pos + 1.0)
        # Reconfigure from 4 anchors to 5 anchors after timeline allocation (must not overflow).
        helper_re = self.build_helper(
            FOUR_ANCHORS_DEFAULT, spool_flattening=0.02, strained_spool_storage=True)
        helper_re.set_active(True)
        helper_re.prepare_flush(tq_long, 2.0, 0.0)
        anc5 = ffi.new('double[]', [float(c) for p in FIVE_ANCHORS_DEFAULT for c in p])
        att5 = ffi.new('double[]', [0.0] * 15)
        min5 = ffi.new('double[]', [3.0] * 5)
        max5 = ffi.new('double[]', [120.0] * 5)
        guy5 = ffi.new('double[]', [0.0] * 5)
        ma5 = ffi.new('int[]', [1] * 5)
        lpa5 = ffi.new('int[]', [1] * 5)
        lib.winch_flex_configure(
            helper_re.ptr, 5, anc5, att5, 0.0, 2.0, 18000.0, min5, max5, guy5,
            1, 0, 0, ma5, lpa5, 0.02, 1)
        helper_re.num = 5
        helper_re.prepare_flush(tq_long, 2.0, 0.0)
        s4 = helper_re.get_spool_summary(4)
        self.assertTrue(math.isfinite(s4[0]) and math.isfinite(s4[1]))
        self.assertGreaterEqual(s4[2], 0)
        self.assertGreater(abs(s4[0]), 0.0)

        # Input shaper forwarding preserves stepgen timeline lookup while keeping coord queries read-only,
        # AND winch_flex_set_shaper integrates the actual shaped trajectory (pre/post active + reversal)
        # rather than the unshaped trapq!
        raw_sh_sk = ffi.gc(lib.winch_stepper_alloc(helper.ptr, 0), lib.free)
        shaper_sk = ffi.gc(lib.input_shaper_alloc(), lib.free)
        self.assertEqual(lib.input_shaper_set_sk(shaper_sk, raw_sh_sk), 0)
        # Wide ZV pulses so shaped smoothing noticeably rounds a sharp X reversal while Z changes tension.
        a_p = ffi.new('double[]', [0.5, 0.5])
        t_p = ffi.new('double[]', [-0.04, 0.04])
        self.assertEqual(lib.input_shaper_set_shaper_params(shaper_sk, b'x', 2, a_p, t_p), 0)
        a_z = ffi.new('double[]', [0.5, 0.5])
        t_z = ffi.new('double[]', [-0.03, 0.03])
        self.assertEqual(lib.input_shaper_set_shaper_params(shaper_sk, b'z', 2, a_z, t_z), 0)
        tq_sh = ffi.gc(lib.trapq_alloc(), lib.trapq_free)
        # Sharp reversal at t=2.0 while Z rises from 0 -> 180 -> 360 (changing static tension)
        d1 = math.sqrt(180.0**2 + 180.0**2)
        lib.trapq_append(tq_sh, 1.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 180.0 / d1, 0.0, 180.0 / d1, d1, d1, 0.0)
        lib.trapq_append(tq_sh, 2.0, 0.0, 1.0, 0.0, 180.0, 0.0, 180.0, -180.0 / d1, 0.0, 180.0 / d1, d1, d1, 0.0)
        helper_ref_sh = self.build_helper(
            FOUR_ANCHORS_DEFAULT, spring=18000.0, mover_weight=2.0,
            min_force=[12.0] * 4, max_force=[120.0] * 4,
            mechanical_advantage=ma, lines_per_axis=n, guy_wires=guy,
            spool_flattening=.030, strained_spool_storage=True,
            home_tension=[35.0] * 4, initial_storage_tension=[15.0] * 4)
        helper_ref_sh.set_active(True)
        for i, u in enumerate(ma):
            helper_ref_sh.set_spool_params(i, 2. * math.pi * radius / u, steps_per_rev)
        # Independent Python shaped trajectory reference matching C integrate_trapq_segment 2ms cadence
        def _raw_pos(t):
            if t <= 1.0:
                return (0.0, 0.0, 0.0)
            if t <= 2.0:
                u = t - 1.0
                return (180.0 * u, 0.0, 180.0 * u)
            if t <= 3.0:
                u = t - 2.0
                return (180.0 * (1.0 - u), 0.0, 180.0 + 180.0 * u)
            return (0.0, 0.0, 360.0)
        for k in range(int(round((3.04 - 0.96) / 0.001)) + 1):
            tk = 0.96 + 0.001 * k
            x_sh = 0.5 * _raw_pos(tk - 0.04)[0] + 0.5 * _raw_pos(tk + 0.04)[0]
            z_sh = 0.5 * _raw_pos(tk - 0.03)[2] + 0.5 * _raw_pos(tk + 0.03)[2]
            helper_ref_sh.commit_pose((x_sh, 0.0, z_sh))
        # Walk trapq to evaluate exact shaped coords across pre/active/post tails
        helper.reset_physics_state()
        helper.set_shaper(shaper_sk)
        lib.itersolve_set_trapq(shaper_sk, tq_sh, 2. * math.pi * radius / (ma[0] * steps_per_rev))
        lib.itersolve_set_position(shaper_sk, 0.0, 0.0, 0.0)
        ssm_sh = ffi.gc(lib.steppersyncmgr_alloc(), lib.steppersyncmgr_free)
        ss_sh = lib.steppersyncmgr_alloc_steppersync(ssm_sh)
        lib.steppersync_set_time(ss_sh, 0., 1_000_000.)
        se_sh = lib.steppersync_alloc_syncemitter(ss_sh, b'sh0', 1)
        lib.syncemitter_set_stepper_kinematics(se_sh, shaper_sk)
        helper.prepare_flush(tq_sh, 3.1, 0.0)
        self.assertEqual(lib.steppersyncmgr_gen_steps(ssm_sh, 0.0, 3.1, 0.0), ffi.NULL)
        sh_end = lib.itersolve_get_commanded_pos(shaper_sk)
        expected_end = lib.itersolve_calc_position_from_coord(shaper_sk, 0.0, 0.0, 360.0)
        self.assertAlmostEqual(sh_end, expected_end, delta=0.02)
        for ax in range(4):
            got_e, got_r, _ = helper.get_spool_summary(ax)
            ref_e, ref_r, _ = helper_ref_sh.get_spool_summary(ax)
            self.assertAlmostEqual(got_e, ref_e, delta=1e-3)
            self.assertAlmostEqual(got_r, ref_r, delta=1e-3)
        # Compare shaped history vs unshaped flush on the same reversal path (must differ measurably near reversal!).
        helper_unshaped = self.build_helper(
            FOUR_ANCHORS_DEFAULT, spring=18000.0, mover_weight=2.0,
            min_force=[12.0] * 4, max_force=[120.0] * 4,
            mechanical_advantage=ma, lines_per_axis=n, guy_wires=guy,
            spool_flattening=.030, strained_spool_storage=True,
            home_tension=[35.0] * 4, initial_storage_tension=[15.0] * 4)
        helper_unshaped.set_active(True)
        for i, u in enumerate(ma):
            helper_unshaped.set_spool_params(i, 2. * math.pi * radius / u, steps_per_rev)
        helper_unshaped.prepare_flush(tq_sh, 3.1, 0.0)
        # Shaped rounding at x=180 winds less than unshaped sharp corner -> distinct rest/enc state, zero uncertainty.
        self.assertNotAlmostEqual(helper.get_spool_summary(2)[0], helper_unshaped.get_spool_summary(2)[0], delta=1e-4)
        self.assertNotAlmostEqual(helper.get_spool_summary(3)[0], helper_unshaped.get_spool_summary(3)[0], delta=5e-5)
        self.assertFalse(helper.is_uncertain())
        before_sh_spec = helper.get_spool_summary(0)
        _ = lib.itersolve_calc_position_from_coord(shaper_sk, 200.0, -100.0, 50.0)
        self.assertEqual(helper.get_spool_summary(0), before_sh_spec)
        helper.set_shaper(None)

        # Sub-knot discard_after_ex(tq, t_mid) interpolates smoothly without introducing uncertainty,
        # while uninterpolated discard_after(t_mid) flags uncertainty and shutdown always flags uncertainty.
        helper.reset_physics_state()
        tq2 = ffi.gc(lib.trapq_alloc(), lib.trapq_free)
        lib.trapq_append(tq2, 0.0, 0.0, 1.0, 0.0, 0., 0., 0., -0.6, -0.8, 0.0, 200.0, 200.0, 0.0)
        lib.trapq_append(tq2, 1.0, 0.0, 1.0, 0.0, -120., -160., 0., 0.6, 0.8, 0.0, 200.0, 200.0, 0.0)
        helper.prepare_flush(tq2, 2.5, 0.0)
        helper.discard_after_ex(tq2, 1.357, mark_uncertain=False)
        self.assertFalse(helper.is_uncertain())
        snap_interp = [helper.get_spool_summary(i) for i in range(4)]

        helper.reset_physics_state()
        tq_mid_ref = ffi.gc(lib.trapq_alloc(), lib.trapq_free)
        lib.trapq_append(tq_mid_ref, 0.0, 0.0, 1.0, 0.0, 0., 0., 0., -0.6, -0.8, 0.0, 200.0, 200.0, 0.0)
        lib.trapq_append(tq_mid_ref, 1.0, 0.0, 0.357, 0.0, -120., -160., 0., 0.6, 0.8, 0.0, 200.0, 200.0, 0.0)
        helper.prepare_flush(tq_mid_ref, 1.357, 0.0)
        for a, b in zip(snap_interp, [helper.get_spool_summary(i) for i in range(4)]):
            self.assertAlmostEqual(a[0], b[0], delta=1e-4)
            self.assertAlmostEqual(a[1], b[1], delta=1e-4)

        helper.reset_physics_state()
        helper.prepare_flush(tq2, 2.5, 0.0)
        helper.discard_after(1.357)
        self.assertTrue(helper.is_uncertain())

        # Note: discard_after at an exact knot preserves sticky uncertainty if already set!
        helper.discard_after_ex(tq2, 1.0, mark_uncertain=False)
        self.assertTrue(helper.is_uncertain())
        helper.reset_physics_state()
        helper.prepare_flush(tq2, 2.5, 0.0)
        helper.discard_after(1.0)
        self.assertFalse(helper.is_uncertain())
        snap_discarded = [helper.get_spool_summary(i) for i in range(4)]

        helper.reset_physics_state()
        tq_ref = ffi.gc(lib.trapq_alloc(), lib.trapq_free)
        lib.trapq_append(tq_ref, 0.0, 0.0, 1.0, 0.0, 0., 0., 0., -0.6, -0.8, 0.0, 200.0, 200.0, 0.0)
        helper.prepare_flush(tq_ref, 1.0, 0.0)
        for a, b in zip(snap_discarded, [helper.get_spool_summary(i) for i in range(4)]):
            self.assertAlmostEqual(a[0], b[0], delta=1e-12)
            self.assertAlmostEqual(a[1], b[1], delta=1e-12)
            self.assertEqual(a[2], b[2])

        # G5 vs S6 separation and non-blocking uncertainty:
        # (a) Updating G5 home_tension via winch_flex_set_swivels after winding must NOT wipe coils or mark uncertain!
        pre_g5 = [helper.get_spool_summary(i) for i in range(4)]
        self.assertGreater(max(c for _, _, c in pre_g5), 0)
        self.assertFalse(helper.is_uncertain())
        swivel_r = ffi.new('double[]', [0.0] * 4)
        swivel_a = ffi.new('double[]', [0.0] * 12)
        lib.winch_flex_set_swivels(helper.ptr, swivel_r, swivel_a, ffi.new('double[]', [55.0] * 4))
        self.assertFalse(helper.is_uncertain())
        self.assertEqual([helper.get_spool_summary(i) for i in range(4)], pre_g5)
        lib.winch_flex_set_swivels(helper.ptr, swivel_r, swivel_a, ffi.new('double[]', [35.0] * 4))

        # (b) Resending identical S6 initial_storage_tension is a no-op; changing it after motion preserves coils & sets uncertain.
        helper.set_initial_storage_tension([15.0] * 4)
        self.assertFalse(helper.is_uncertain())
        self.assertEqual([helper.get_spool_summary(i) for i in range(4)], pre_g5)
        helper.set_initial_storage_tension([25.0] * 4)
        self.assertTrue(helper.is_uncertain())
        self.assertEqual([helper.get_spool_summary(i) for i in range(4)], pre_g5)
        self.assertEqual(kin.get_status(0.0)['spool_history']['initial_storage_tension'], [25.0] * 4)

        # (c) Unknown storage history (is_uncertain() == True) MUST NOT block normal operation!
        fake_move = Mock()
        fake_move.end_pos = (100.0, -80.0, 60.0)
        kin.check_move(fake_move)
        _ = helper.calc_arrays((100.0, -80.0, 60.0))
        _ = lib.itersolve_calc_position_from_coord(steppers[0], 100.0, -80.0, 60.0)
        kin.home(homing_state)
        self.assertTrue(helper.is_uncertain())
        kin.set_position([10.0, 10.0, 10.0], "xyz")
        self.assertTrue(helper.is_uncertain())
        helper.prepare_flush(tq_ref, 1.0, 0.0)
        self.assertTrue(helper.is_uncertain())

        # (d) WINCH_RESET_SPOOL_HISTORY accepts optional TENSION= estimate and clears coils & uncertainty.
        kin.toolhead.get_position.return_value = (0.0, 0.0, 0.0)
        gcmd_t = Mock()
        gcmd_t.get.side_effect = lambda key, default=None: '12.5' if key == 'TENSION' else default
        kin.cmd_WINCH_RESET_SPOOL_HISTORY(gcmd_t)
        self.assertFalse(helper.is_uncertain())
        self.assertEqual(kin.get_status(0.0)['spool_history']['initial_storage_tension'], [12.5] * 4)
        self.assertEqual([helper.get_spool_summary(i) for i in range(4)], [(0.0, 0.0, 0)] * 4)
        out_unwind_12 = helper.calc_arrays((0.0, 0.0, -50.0))[1][3]
        gcmd_t0 = Mock()
        gcmd_t0.get.side_effect = lambda key, default=None: '0.0' if key == 'TENSION' else default
        kin.cmd_WINCH_RESET_SPOOL_HISTORY(gcmd_t0)
        out_unwind_0 = helper.calc_arrays((0.0, 0.0, -50.0))[1][3]
        self.assertGreater(abs(out_unwind_12 - out_unwind_0), 0.001)

    def line_forces(self, helper, pos, spring, guy_wire):
        distances, flex = helper.calc_arrays(pos)
        return [-f * spring / (d + guy_wire)
                for d, f in zip(distances, flex)], distances

    def wrench_residual(self, anchors, attachments, pos, forces, distances,
                        weight):
        force = [0.0, 0.0, -weight]
        moment = [0.0, 0.0, 0.0]
        for anchor, arm, tension, dist in zip(anchors, attachments, forces,
                                              distances):
            pull = [tension * (anchor[i] - pos[i]) / dist for i in range(3)]
            for i in range(3):
                force[i] += pull[i]
            moment[0] += arm[1] * pull[2] - arm[2] * pull[1]
            moment[1] += arm[2] * pull[0] - arm[0] * pull[2]
            moment[2] += arm[0] * pull[1] - arm[1] * pull[0]
        return force, moment

    def test_attachments_balance_moments_on_the_mover(self):
        # Eight lines from the corners of a 400 mm cube
        corners = [(x, y, z) for z in (200.0, -200.0)
                   for x, y in ((200.0, -200.0), (200.0, 200.0),
                                (-200.0, 200.0), (-200.0, -200.0))]
        anchors = [(1284.9 * x / 200.0, 1284.9 * y / 200.0,
                    1900.0 if z > 0.0 else -280.0) for x, y, z in corners]
        mass, spring, guy_wire = 0.216, 20000.0, 117.2
        weight = mass * 9.81
        options = dict(mover_weight=mass, spring=spring,
                       min_force=[3.0] * 8, max_force=[170.0] * 8,
                       guy_wires=[guy_wire] * 8)
        point = self.build_helper(anchors, **options)
        rigid = self.build_helper(anchors, attachments=corners, **options)
        for helper in (point, rigid):
            helper.set_active(True)
        previous = None
        for step in range(61):
            pos = (10.0 * step, 6.0 * step, 0.0)
            forces, distances = self.line_forces(rigid, pos, spring, guy_wire)
            force, moment = self.wrench_residual(
                anchors, corners, pos, forces, distances, weight)
            for value in force:
                self.assertAlmostEqual(value, 0.0, delta=0.05)
            for value in moment:
                # N*mm
                self.assertAlmostEqual(value, 0.0, delta=20.0)
            for tension in forces:
                self.assertGreaterEqual(tension, 3.0 - 1e-6)
            if previous is not None:
                for now, before in zip(forces, previous):
                    self.assertLess(abs(now - before), 2.0)
            previous = forces
        # The point model leaves a moment for the lines to resolve by
        # tilting the mover.
        pos = (500.0, 300.0, 0.0)
        forces, distances = self.line_forces(point, pos, spring, guy_wire)
        _, moment = self.wrench_residual(
            anchors, corners, pos, forces, distances, weight)
        self.assertGreater(max(abs(value) for value in moment), 200.0)

    def test_four_anchor_small_perturbation(self):
        helper = self.build_helper(FOUR_ANCHORS_DEFAULT)
        origin_lengths, _, _ = self.spool_lengths(helper, (0.0, 0.0, 0.0))

        def rel(lengths):
            return [l - o for l, o in zip(lengths, origin_lengths)]

        left = rel(self.spool_lengths(helper, (16.3, 0.0, 0.0))[0])
        nominal = rel(self.spool_lengths(helper, (16.4, 0.0, 0.0))[0])
        right = rel(self.spool_lengths(helper, (16.5, 0.0, 0.0))[0])

        for i in range(4):
            self.assertLess(abs(left[i] - nominal[i]), 0.2)
            self.assertLess(abs(right[i] - nominal[i]), 0.2)
            self.assertLess(abs(left[i] - right[i]), 0.2)
        for i in range(3):
            self.assertGreaterEqual(abs(left[i] - nominal[i]), 0.0)
            self.assertGreaterEqual(abs(right[i] - nominal[i]), 0.0)
            self.assertGreaterEqual(abs(left[i] - right[i]), 0.0)

    def test_five_mm_range_changes_on_geared_drums(self):
        # Motor angles for the historical HP5 comparison setup, 75 mm
        # radius at zero. Each pair spans 5 mm of signed effector travel.
        reeving = [2, 2, 2, 2, 4]
        angles = [(0., 97.40468684948787, 5.),
                  (1234.5, 1137.0518275729808, -5.),
                  (5000., 5097.596198059276, 5.),
                  (-5000., -5097.21022439904, -5.),
                  (2000., 2194.966134559671, 5.)]
        gear = 255. / 20.
        helper = self.build_helper(FIVE_ANCHORS_DEFAULT, buildup_factor=.043003,
                                   mechanical_advantage=reeving)
        for i, (start, end, error) in enumerate(angles):
            rotation = 2. * math.pi * 75. / reeving[i]
            helper.set_spool_params(i, rotation, 3200. * gear)
            scale = rotation / (360. * gear)
            delta = (helper.motor_to_line_pos(i, end * scale)
                     - helper.motor_to_line_pos(i, start * scale))
            self.assertAlmostEqual(delta, error, places=10)

    def test_buildup_model_matches_closed_form_with_gearing(self):
        buildup = 0.6366197723675814
        rotation_distance = 246.20
        steps_per_rotation = 3200.0 * 12.75
        helper = self.build_helper(((0.0, 0.0, 0.0),),
                                   mover_weight=0.0,
                                   spring=0.0,
                                   target=0.0,
                                   buildup_factor=buildup,
                                   mechanical_advantage=[1])
        helper.set_spool_params(0, rotation_distance, steps_per_rotation)
        motor_pos = 18.5
        actual = helper.motor_to_line_pos(0, motor_pos)
        expected = self.expected_motor_to_line_pos(
            motor_pos, rotation_distance, steps_per_rotation, buildup, 1)
        self.assertAlmostEqual(actual, expected, places=12)

    def test_buildup_model_scales_with_mechanical_advantage(self):
        buildup = 0.6366197723675814
        rotation_distance = 123.10
        steps_per_rotation = 3200.0 * 12.75
        helper = self.build_helper(((0.0, 0.0, 0.0),),
                                   mover_weight=0.0,
                                   spring=0.0,
                                   target=0.0,
                                   buildup_factor=buildup,
                                   mechanical_advantage=[2])
        helper.set_spool_params(0, rotation_distance, steps_per_rotation)
        motor_pos = 18.5
        actual = helper.motor_to_line_pos(0, motor_pos)
        expected = self.expected_motor_to_line_pos(
            motor_pos, rotation_distance, steps_per_rotation, buildup, 2)
        self.assertAlmostEqual(actual, expected, places=12)

    def test_small_buildup_preserves_submillimetre_motor_motion(self):
        helper = self.build_helper(((0., 0., 0.),), mover_weight=0.,
                                   target=0., spring=0., buildup_factor=1e-10)
        helper.set_spool_params(0, 250., 3200.)
        for motor in (-0.001, 0.001):
            self.assertAlmostEqual(helper.motor_to_line_pos(0, motor), motor,
                                   delta=1e-14)

    def test_m666_round_trip_on_a_changing_radius_drum(self):
        radius, rotation_steps, buildup = 40., 3200, .6
        step_mm = 2 * math.pi * radius / rotation_steps
        pose = (400., -300., 200.)
        force, ea = 40., 20000.
        kin = WinchKinematics.__new__(WinchKinematics)
        kin.flex_helper = self.build_helper(
            FOUR_ANCHORS_DEFAULT, spring=ea, buildup_factor=buildup,
            guy_wires=[200.] * 4, min_force=[force] * 4, max_force=[force] * 4)
        kin.flex_helper.set_active(False)
        kin.toolhead, kin.stepper_enable, kin.force_move = Mock(), Mock(), Mock()
        kin.toolhead.get_position.return_value = pose
        kin.pretension_speed, kin.pretension_accel = 3., 1.
        kin.pretension_min_delta = .0005
        kin.steppers = []
        for i in range(4):
            kin.flex_helper.set_spool_params(i, 2 * math.pi * radius, rotation_steps)
            st = MCU_stepper.__new__(MCU_stepper)
            st._name = 'stepper_' + chr(ord('a') + i)
            st._step_dist, st._mcu_position_offset = step_mm, 0.
            st._stepper_kinematics = ffi.gc(lib.winch_stepper_alloc(kin.flex_helper.ptr, i), lib.free)
            kin.steppers.append(st)
        kin.set_position(pose, '')
        initial = [s.get_commanded_position() for s in kin.steppers]
        physical = initial.copy()

        def motor_mm(payout):
            return 2 * radius * payout / (radius + math.sqrt(radius**2 - buildup * payout))

        for mode in (1, 0):
            before = [s.get_commanded_position() for s in kin.steppers]
            gcmd = Mock()
            gcmd.get_int.side_effect = lambda key, *args, **kwargs: mode if key == 'F' else None
            kin.force_move.manual_move.reset_mock()
            kin.cmd_M666(gcmd)
            calls = kin.force_move.manual_move.call_args_list
            self.assertEqual(len(calls), 4)
            for i, (st, anchor, call) in enumerate(zip(kin.steppers, FOUR_ANCHORS_DEFAULT, calls)):
                routed = math.dist(pose, anchor)
                payout = routed - math.dist((0., 0., 0.), anchor)
                extension = force * (routed + 200.) / ea
                target = motor_mm(payout - mode * extension)
                driver, delta, speed, accel = call.args
                self.assertIs(driver, st)
                self.assertAlmostEqual(delta, target - before[i], places=8)
                self.assertAlmostEqual(st.get_commanded_position(), target, places=8)
                physical[i] += round(delta / step_mm) * step_mm
                self.assertAlmostEqual(physical[i], target, delta=step_mm / 2)
        for actual, start in zip(physical, initial):
            self.assertAlmostEqual(actual, start, delta=step_mm)

    def test_startup_flex_stretches_the_lines_once(self):
        # Flex enabled by the config must reel in the same stretch as homing
        # with flex off and then sending M666 F1, and never do it twice.
        step_mm, force, ea = 2 * math.pi * 40. / 3200, 40., 20000.
        stretch = [force * (math.dist((0., 0., 0.), a) + 200.) / ea
                   for a in FOUR_ANCHORS_DEFAULT]

        def machine():
            kin = WinchKinematics.__new__(WinchKinematics)
            kin.flex_helper = self.build_helper(
                FOUR_ANCHORS_DEFAULT, spring=ea, guy_wires=[200.] * 4,
                min_force=[force] * 4, max_force=[force] * 4)
            kin.flex_helper.set_active(True)
            kin.toolhead, kin.stepper_enable, kin.force_move = Mock(), Mock(), Mock()
            kin.pretension_speed, kin.pretension_accel = 3., 1.
            kin.pretension_min_delta = .0005
            kin.steppers = []
            for i in range(4):
                kin.flex_helper.set_spool_params(i, 2 * math.pi * 40., 3200)
                st = MCU_stepper.__new__(MCU_stepper)
                st._name = 'stepper_' + chr(ord('a') + i)
                st._step_dist, st._mcu_position_offset = step_mm, 0.
                st._stepper_kinematics = ffi.gc(
                    lib.winch_stepper_alloc(kin.flex_helper.ptr, i), lib.free)
                kin.steppers.append(st)
            place(kin, (0., 0., 0.))
            kin._unstretched_pose = [0., 0., 0.]
            return kin

        def place(kin, pose):
            kin.toolhead.get_position.return_value = list(pose)
            kin.set_position(list(pose), '')

        def send(kin, command):
            # Returns the motor moves in mm of line, or None when nothing moved
            kin.force_move.manual_move.reset_mock()
            if command == 'G28':
                homing_state = Mock()
                homing_state.set_homed_position.side_effect = lambda pos: place(kin, pos)
                kin.home(homing_state)
            else:
                gcmd = Mock(error=RuntimeError)
                gcmd.get_int.side_effect = lambda key, *a, **k: (
                    int(command[-1]) if key == 'F' else None)
                kin.cmd_M666(gcmd)
            calls = kin.force_move.manual_move.call_args_list
            return [call.args[1] for call in calls] or None

        reel_in, release = [-s for s in stretch], stretch
        for commands in (
                (('G28', reel_in), ('G28', None), ('M666 F1', None)),
                (('M666 F1', reel_in), ('G28', None), ('M666 F1', None)),
                (('G28', reel_in), ('M666 F0', release), ('G28', None), ('M666 F1', reel_in)),
                (('M666 F0', None), ('G28', None), ('M666 F1', reel_in), ('G28', None))):
            kin = machine()
            for step, (command, expected) in enumerate(commands):
                with self.subTest(commands=[c for c, _ in commands], step=step):
                    moved = send(kin, command)
                    if expected is None:
                        self.assertIsNone(moved)
                    else:
                        self.assertEqual(len(moved), 4)
                        for delta, target in zip(moved, expected):
                            self.assertAlmostEqual(delta, target, places=8)

        # A retry after a failed transition must not repeat the finished motors
        for setup, failing, retry, expected in (
                ((), 'G28', 'G28', reel_in[1:]),
                ((), 'M666 F1', 'M666 F1', reel_in[1:]),
                (('G28',), 'M666 F0', 'M666 F0', release[1:]),
                (('G28',), 'M666 F0', 'M666 F1', reel_in[:1])):
            with self.subTest(failing=failing, retry=retry):
                kin = machine()
                for command in setup:
                    send(kin, command)
                manual_move = kin.force_move.manual_move
                manual_move.side_effect = [None, RuntimeError('stopped')]
                with self.assertRaises(RuntimeError):
                    send(kin, failing)
                manual_move.side_effect = None
                moved = send(kin, retry)
                self.assertEqual(len(moved), len(expected))
                for delta, target in zip(moved, expected):
                    self.assertAlmostEqual(delta, target, places=8)
                self.assertIsNone(send(kin, retry))

    def test_four_anchor_near_singularity(self):
        helper = self.build_helper(FOUR_ANCHORS_PROBLEM)
        origin_lengths, _, _ = self.spool_lengths(helper, (0.0, 0.0, 0.0))

        def rel(lengths):
            return [l - o for l, o in zip(lengths, origin_lengths)]

        left = rel(self.spool_lengths(helper, (-0.1, 0.0, 0.0))[0])
        nominal = [0.0] * len(origin_lengths)
        right = rel(self.spool_lengths(helper, (0.1, 0.0, 0.0))[0])

        for i in range(4):
            self.assertLess(abs(left[i] - nominal[i]), 10.0)
            self.assertLess(abs(right[i] - nominal[i]), 10.0)
            self.assertLess(abs(left[i] - right[i]), 10.0)
        for i in range(3):
            self.assertGreater(abs(left[i] - nominal[i]), 0.0001)
            self.assertGreater(abs(right[i] - nominal[i]), 0.0001)
            self.assertGreater(abs(left[i] - right[i]), 0.0001)

    def test_five_anchor_mass_zero(self):
        helper = self.build_helper(FIVE_ANCHORS_DEFAULT,
                                   mover_weight=0.0,
                                   spring=0.0,
                                   target=0.0)
        self.assertFalse(helper.enabled)
        for pos in ((0.0, 0.0, 0.0), (100.0, -50.0, 10.0)):
            lengths, distances, flex = self.spool_lengths(helper, pos)
            for d, f, l in zip(distances, flex, lengths):
                self.assertAlmostEqual(f, 0.0, places=9)
                self.assertAlmostEqual(l, d, places=9)

    def test_five_anchor_origin(self):
        helper = self.build_helper(FIVE_ANCHORS_DEFAULT)
        helper.set_active(False)
        lengths, distances, flex = self.spool_lengths(helper, (0.0, 0.0, 0.0))
        for d, f, l in zip(distances, flex, lengths):
            self.assertAlmostEqual(f, 0.0, places=9)
            self.assertAlmostEqual(l, d, places=9)

    def test_structural_compliance_l3_decoupled_from_s4_spool_storage(self):
        """L3 winch_structural_compliance adds to span flex/home_flex without entering S4 drum strain or invalidating coils."""
        ea_stiff = 1_000_000.0
        c_struct = [0.25, 0.25, 0.25, 0.25]
        common = dict(
            anchors=FOUR_ANCHORS_DEFAULT,
            mover_weight=0.0,
            spring=ea_stiff,
            min_force=[20., 20., 20., 20.],
            max_force=[20., 20., 20., 20.],
            guy_wires=[200., 200., 200., 200.],
            buildup_factor=0.0,
            spool_flattening=0.0,
            strained_spool_storage=True,
            home_tension=[40., 40., 40., 40.],
            initial_storage_tension=[40., 40., 40., 40.],
        )
        helper_0 = self.build_helper(**common, structural_compliance=[0., 0., 0., 0.])
        helper_l3 = self.build_helper(**common, structural_compliance=c_struct)
        helper_0.set_active(True)
        helper_l3.set_active(True)
        for h in (helper_0, helper_l3):
            for i in range(4):
                h.ffi_lib.winch_flex_set_spool_params(h.ptr, i, 2.0 * math.pi * 50.0, 3200.0)
            h.ffi_lib.winch_flex_reset_physics_state(h.ptr)

        pose = (120.0, -80.0, 90.0)
        d0, f0 = helper_0.calc_arrays(pose)
        dl3, fl3 = helper_l3.calc_arrays(pose)
        # Span flex shifts by exact L3 difference: (T_home - F) * C_struct = (40 - 20) * 0.25 = +5.0 mm per axis!
        for i in range(4):
            self.assertAlmostEqual(dl3[i], d0[i], places=9)
            self.assertAlmostEqual(fl3[i] - f0[i], (40.0 - 20.0) * 0.25, places=2)

        # Winding onto drums via commit_pose produces nearly identical tiny rope-only storage deficit
        # (structural compliance does NOT enter S4 drum strain), and updating structural_compliance
        # preserves wound coils, deficit, and uncertainty flag!
        helper_l3.ffi_lib.winch_flex_commit_pose(helper_l3.ptr, *pose)
        summary_before = [helper_l3.get_spool_summary(i) for i in range(4)]
        uncertain_before = helper_l3.is_uncertain()
        self.assertTrue(any(s[2] > 0 for s in summary_before))
        self.assertFalse(uncertain_before)
        helper_l3.set_structural_compliance([0.10, 0.10, 0.10, 0.10])
        summary_after = [helper_l3.get_spool_summary(i) for i in range(4)]
        self.assertEqual(summary_after, summary_before)
        self.assertFalse(helper_l3.is_uncertain())
        with self.assertRaises(ValueError):
            helper_l3.set_structural_compliance([-0.01, 0., 0., 0.])
        with self.assertRaises(ValueError):
            helper_l3.set_structural_compliance([float('nan'), 0., 0., 0.])


if __name__ == '__main__':
    unittest.main()
