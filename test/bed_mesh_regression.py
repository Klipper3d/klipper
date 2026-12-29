#!/usr/bin/env python3
# Regression tests for bed mesh fading and probe coordinates
#
# Copyright (C) 2026  Madison Steiner
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import sys
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'klippy'))
import gcode
# Point generation and mesh fitting do not require the probe driver.
with patch.dict(sys.modules, {'extras.probe': Mock()}):
    from extras import bed_mesh


class TestFade(unittest.TestCase):
    def setUp(self):
        config = Mock()
        config.getfloat.side_effect = lambda key, default, **kw: default
        bed = self.bed = bed_mesh.BedMesh.__new__(bed_mesh.BedMesh)
        bed.printer = Mock()
        bed.pmgr = Mock()
        bed.gcode = Mock(error=RuntimeError)
        bed.toolhead = Mock()
        bed.splitter = bed_mesh.MoveSplitter(config, bed.gcode)
        bed.last_position = [0.] * 4
        bed.fade_start, bed.fade_end, bed.fade_dist = 1., 3., 2.
        bed.base_fade_target = .5
        mesh = Mock()
        mesh.get_mesh_params.return_value = dict(min_x=0., min_y=0.,
                                                 max_x=100., max_y=100.)
        mesh.get_profile_name.return_value = 'active'
        mesh.calc_z.return_value = 0.
        mesh.get_z_range.return_value = (-.25, .75)
        bed.set_mesh(mesh)

    def test_position_during_fade(self):
        bed = self.bed
        # Logical Z=2.75 maps above fade_end, but is still in the fade.
        bed.move([0., 0., 2.75, 0.], 10.)
        actual = bed.toolhead.move.call_args[0][0]
        self.assertAlmostEqual(actual[2], 3.1875)
        bed.toolhead.get_position.return_value = actual
        self.assertAlmostEqual(bed.get_position()[2], 2.75)

    def test_split_move_crossing_fade(self):
        self.bed.move([40., 0., 4., 8.], 10.)
        moves = self.bed.toolhead.move.call_args_list
        self.assertGreater(len(moves), 1)
        for args, kwargs in moves:
            x, y, z, e = args[0]
            logical = x / 10.
            offset = min(.5, max(0., (logical - 1.) / 4.))
            self.assertAlmostEqual(z, logical + offset)
            self.assertAlmostEqual(e, 2. * logical)
        self.assertEqual(moves[-1][0][0], [40., 0., 4.5, 8.])

    def test_short_fade_crossing(self):
        bed = self.bed
        # The move is shorter than the 5 mm sampling interval.
        bed.move([1., 0., 4., 8.], 10.)
        moves = [args[0] for args, _ in bed.toolhead.move.call_args_list]
        self.assertEqual(moves, [[.25, 0., 1., 2.], [.75, 0., 3.5, 6.],
                                 [1., 0., 4.5, 8.]])

    def test_descending_fade_with_offset(self):
        bed = self.bed
        bed.tool_offset = .25
        bed.last_position[:] = [0., 0., 4., 8.]
        bed.move([0., 0., 0., 0.], 10.)
        moves = [args[0] for args, _ in bed.toolhead.move.call_args_list]
        self.assertEqual(moves, [[0., 0., 3.25, 5.5], [0., 0., .75, 1.5],
                                 [0., 0., 0., 0.]])

    def test_fade_at_regular_sample(self):
        # First boundary is at the 5 mm check, up to rounding.
        bed = self.bed
        bed.move([19.59591794227563, 0., 4., 4.], 10.)
        moves = [args[0] for args, _ in bed.toolhead.move.call_args_list]
        self.assertEqual(len(moves), 4)
        for move, height in zip(moves, [1., 2.25, 3.5, 4.5]):
            self.assertAlmostEqual(move[2], height)

    def test_fade_at_endpoint(self):
        bed = self.bed
        bed.tool_offset = .7
        bed.last_position[:] = [4., 1., .3, 5.]
        bed.move([4.1, 1., 1., 5.1], 10.)
        self.assertEqual(bed.toolhead.move.call_count, 1)

    def test_noninvertible_fade(self):
        self.bed.base_fade_target = -.5
        mesh = Mock()
        mesh.get_z_range.return_value = (-.5, 1.5)
        with self.assertRaisesRegex(RuntimeError, 'fade'):
            self.bed.set_mesh(mesh)

    def check_rejected_mesh(self, z_range, message):
        bed = self.bed
        active = bed.get_mesh()
        bed.base_fade_target = -.5
        active.get_z_range.return_value = (-.5, .5)
        active.calc_z.return_value = .25
        bed.set_mesh(active)
        bed.tool_offset = .25
        bed.log_fade_complete = False
        bed.last_position[:] = [0., 0., 4., 0.]
        reset = bed.printer.lookup_object('gcode_move').reset_last_position
        reset.reset_mock()
        replacement = Mock()
        replacement.get_z_range.return_value = z_range
        with self.assertRaisesRegex(RuntimeError, message):
            bed.set_mesh(replacement)
        self.assertIs(bed.get_mesh(), active)
        self.assertIs(bed.splitter.z_mesh, active)
        self.assertEqual(bed.fade_target, -.5)
        self.assertEqual(bed.splitter.fade_offset, -.5)
        self.assertEqual(bed.tool_offset, .25)
        self.assertFalse(bed.log_fade_complete)
        self.assertEqual(bed.get_status()['profile_name'], 'active')
        self.assertEqual(bed.last_position, [0., 0., 4., 0.])
        reset.assert_not_called()
        # The next move still uses the original correction.
        bed.move([0., 0., .5, 0.], 10.)
        self.assertAlmostEqual(bed.toolhead.move.call_args[0][0][2], .75)

    def test_reject_replacement_outside_fade_target(self):
        self.check_rejected_mesh((0., .75), 'fade_target lies outside')

    def test_reject_replacement_with_zero_slope(self):
        self.check_rejected_mesh((-.5, 1.5), 'fade range')


class TestMeshPoints(unittest.TestCase):
    def setUp(self):
        cls = bed_mesh.BedMeshCalibrate
        cal = self.cal = cls.__new__(cls)
        cal.origin, cal.radius = (150., 150.), 99.
        cal.mesh_min, cal.mesh_max = (-99., -99.), (99., 99.)
        cal.orig_config = dict(origin=cal.origin, radius=cal.radius,
                               mesh_min=cal.mesh_min, mesh_max=cal.mesh_max)
        cal.mesh_config = dict(x_count=11, y_count=11, algo='direct',
                               mesh_x_pps=0, mesh_y_pps=0, tension=.2)
        cal.bedmesh = Mock()
        cal.gcode = Mock(error=RuntimeError)
        cal._profile_name = None
        cls = bed_mesh.ProbeManager
        mgr = cal.probe_mgr = cls.__new__(cls)
        mgr.orig_config = cal.orig_config
        mgr.zero_ref_pos = None
        mgr.cfg_overshoot = 0.
        mgr.faulty_regions = []
        mgr.substitutes = {}
        mgr.probe_helper = Mock()
        mgr.is_round = True

    def generate(self):
        cal = self.cal
        cal.probe_mgr.generate_points(cal.mesh_config, cal.mesh_min,
                                      cal.mesh_max, cal.radius, cal.origin)
        return cal.probe_mgr.get_base_points()

    def test_round_boundary(self):
        points = self.generate()
        rows = Counter(y for x, y in points)
        self.assertEqual([rows[y] for y in sorted(rows)],
                         [1, 7, 9, 9, 9, 11, 9, 9, 9, 7, 1])
        self.cal.probe_finalize([
            SimpleNamespace(bed_x=x, bed_y=y, bed_z=.001*x + .002*y)
            for x, y in points])
        mesh = self.cal.bedmesh.set_mesh.call_args[0][0]
        for x, y in points:
            self.assertAlmostEqual(mesh.calc_z(x, y), .001*x + .002*y)

    def test_offset_round_bed(self):
        mgr = self.cal.probe_mgr
        mgr.zero_ref_pos = (155., 155.)
        mgr.faulty_regions = [((149., 149.), (151., 151.))]
        points = self.generate()
        self.assertEqual(mgr.zref_mode, bed_mesh.ZrefMode.IN_MESH)
        self.assertEqual(len(mgr.substitutes[points.index((150., 150.))]), 4)

    def adapt(self, polygon):
        self.cal.adaptive_margin = 0.
        self.cal.printer = Mock()
        objects = self.cal.printer.lookup_object('exclude_object', None)
        objects.get_status.return_value = dict(objects=[dict(polygon=polygon)])
        cmd = Mock()
        cmd.get_int.return_value = 1
        cmd.get_float.return_value = 0.
        self.assertTrue(self.cal.set_adaptive_mesh(cmd))

    def test_shifted_adaptive_mesh(self):
        self.adapt([(154., 142.), (166., 142.), (166., 158.), (154., 158.)])
        self.assertEqual(self.cal.origin, (160., 150.))
        self.assertAlmostEqual(self.cal.radius, 10.)
        self.generate()
        self.assertEqual(self.cal.probe_mgr.overshoot, 79.)

    def test_narrow_adaptive_strip(self):
        self.cal.radius = None
        self.adapt([(98.5, 0.), (99., 0.), (99., 10.), (98.5, 10.)])
        self.assertEqual(self.cal.mesh_min[0], 96.)
        self.assertEqual(self.cal.mesh_max[0], 99.)
        self.assertEqual(len(self.generate()), 9)

    def prepare_calibration(self):
        cal = self.cal
        cal.orig_config.update(cal.mesh_config, algo='lagrange')
        cal.adaptive_margin = 0.
        cal.printer = Mock()
        cal.printer.lookup_object.side_effect = (
            lambda key, default=None: cal.gcode if key == 'gcode' else default)
        cal.probe_mgr.start_probe = Mock()
        return cal

    def command(self, **params):
        return gcode.GCodeCommand(self.cal.gcode, "BED_MESH_CALIBRATE",
                                  "BED_MESH_CALIBRATE", params, False)

    def test_invalid_round_count(self):
        cal = self.prepare_calibration()
        mgr = cal.probe_mgr
        # Leave a different grid active to detect premature resets.
        cal._profile_name = 'old'
        cal.origin = (25., 30.)
        cal.mesh_config.update(x_count=5, y_count=5)
        points = self.generate()
        mgr.probe_helper.reset_mock()
        for action in (cal.cmd_BED_MESH_CALIBRATE, cal.dump_calibration):
            for count, error in [('4', 'ROUND_PROBE_COUNT must be odd'),
                                 ('2', 'minimum'), ('bad', 'parse')]:
                with self.subTest(action=action.__name__, count=count):
                    cmd = self.command(ROUND_PROBE_COUNT=count, PROFILE='new',
                                       ADAPTIVE='1')
                    with self.assertRaisesRegex(gcode.CommandError, error):
                        action(cmd)
                    self.assertEqual(cal._profile_name, 'old')
                    self.assertEqual(cal.origin, (25., 30.))
                    self.assertEqual(cal.mesh_config['x_count'], 5)
                    self.assertEqual(cal.mesh_config['y_count'], 5)
                    self.assertIs(mgr.get_base_points(), points)
                    cal.printer.lookup_object.assert_not_called()
                    cal.bedmesh.set_mesh.assert_not_called()
                    mgr.probe_helper.update_probe_points.assert_not_called()
                    mgr.start_probe.assert_not_called()

    def test_pending_manual_probe(self):
        cal = self.prepare_calibration()
        cal._profile_name = 'full'
        cal.origin = (125., 140.)
        points = self.generate()
        mgr = cal.probe_mgr
        mgr.probe_helper.reset_mock()
        cal.printer.config_error = ValueError
        # An existing ACCEPT handler marks a pending manual point.
        cal.gcode.register_command.side_effect = ValueError
        self.assertIs(cal.dump_calibration()["points"], points)
        for action in (cal.dump_calibration, cal.cmd_BED_MESH_CALIBRATE):
            with self.subTest(action=action.__name__):
                cmd = self.command(ADAPTIVE='1', ROUND_PROBE_COUNT='5',
                                   PROFILE='replacement')
                with self.assertRaisesRegex(RuntimeError, "manual Z probe"):
                    action(cmd)
                self.assertEqual(cal._profile_name, 'full')
                self.assertEqual(cal.origin, (125., 140.))
                self.assertEqual(cal.mesh_config['x_count'], 11)
                self.assertIs(mgr.get_base_points(), points)
                mgr.probe_helper.update_probe_points.assert_not_called()
                mgr.start_probe.assert_not_called()
                cal.bedmesh.set_mesh.assert_not_called()
        # Once ACCEPT is released an override can generate a fresh path.
        cal.gcode.register_command.side_effect = None
        dump = cal.dump_calibration(self.command(ROUND_PROBE_COUNT='5'))
        self.assertEqual(dump["config"]["x_count"], 5)

    def test_adaptive_round_count(self):
        cal = self.prepare_calibration()
        objects = Mock()
        cal.printer.lookup_object.side_effect = (
            {'gcode': cal.gcode, 'exclude_object': objects}.get)
        # The 60 mm span needs four points, rounded up to five.
        for box, count, name in [([(120, 130), (180, 170)], 5, None),
                                 ([(60, 60), (240, 240)], 11, None),
                                 ([], 11, 'new')]:
            items = [dict(polygon=box)] if box else []
            objects.get_status.return_value = dict(objects=items)
            cmd = self.command(ROUND_PROBE_COUNT='11', PROFILE='new',
                               ADAPTIVE='1')
            cal.cmd_BED_MESH_CALIBRATE(cmd)
            self.assertEqual(cal.mesh_config['x_count'], count)
            self.assertEqual(cal.mesh_config['y_count'], count)
            self.assertEqual(cal._profile_name, name)
        self.assertEqual(cal.probe_mgr.start_probe.call_count, 3)

    def test_round_and_rectangular_counts(self):
        cal = self.prepare_calibration()
        cal.cmd_BED_MESH_CALIBRATE(self.command(ROUND_PROBE_COUNT='3'))
        self.assertEqual(len(cal.probe_mgr.get_base_points()), 5)
        self.assertEqual(cal._profile_name, 'default')
        cal.bedmesh.set_mesh.assert_called_once_with(None)
        cal.orig_config.update(radius=None, origin=None)
        cal.cmd_BED_MESH_CALIBRATE(self.command(PROBE_COUNT='4,6'))
        self.assertEqual(len(cal.probe_mgr.get_base_points()), 24)
        self.assertEqual(cal.probe_mgr.start_probe.call_count, 2)


if __name__ == '__main__':
    unittest.main()
