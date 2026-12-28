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
# Point generation and mesh fitting do not require the probe driver.
with patch.dict(sys.modules, {'extras.probe': Mock()}):
    from extras import bed_mesh


class TestFade(unittest.TestCase):
    def setUp(self):
        config = Mock()
        config.getfloat.side_effect = lambda key, default, **kw: default
        bed = self.bed = bed_mesh.BedMesh.__new__(bed_mesh.BedMesh)
        bed.printer = Mock()
        bed.update_status = Mock()
        bed.gcode = Mock(error=RuntimeError)
        bed.toolhead = Mock()
        bed.splitter = bed_mesh.MoveSplitter(config, bed.gcode)
        bed.last_position = [0.] * 4
        bed.fade_start, bed.fade_end, bed.fade_dist = 1., 3., 2.
        bed.base_fade_target = .5
        mesh = Mock()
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

    def test_noninvertible_fade(self):
        self.bed.base_fade_target = -.5
        mesh = Mock()
        mesh.get_z_range.return_value = (-.5, 1.5)
        with self.assertRaisesRegex(RuntimeError, 'fade'):
            self.bed.set_mesh(mesh)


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


if __name__ == '__main__':
    unittest.main()
