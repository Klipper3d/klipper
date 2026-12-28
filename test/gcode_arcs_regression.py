#!/usr/bin/env python3
# Regression tests for arc moves through the G-code coordinate transform
#
# Copyright (C) 2026  Madison Steiner
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'klippy'))
from extras import gcode_arcs, gcode_move


class Command(dict):
    get_float = get_int = dict.get

    def get_command_parameters(self):
        return self


class TestArcs(unittest.TestCase):
    def setUp(self):
        config = Mock()
        config.getfloat.return_value = 1.
        printer = config.get_printer()
        gcode = printer.lookup_object('gcode')
        gcode.Coord = tuple
        gcode.create_gcode_command.side_effect = lambda c, l, p: Command(p)
        self.move = gcode_move.GCodeMove(config)
        printer.load_object.return_value = self.move
        self.arcs = gcode_arcs.ArcSupport(config)
        self.path = []
        self.move.move_with_transform = self.record

    def record(self, pos, speed):
        self.path.append(tuple(pos))

    def test_offset_full_turn(self):
        self.move.cmd_SET_GCODE_OFFSET(Command(X=.2))
        self.move.cmd_G1(Command(X=127.9, Y=100., Z=.2, E=1.))
        self.move.cmd_M83(None)
        self.path.clear()
        self.arcs.cmd_G3(Command(X=127.9, Y=100., J=10., E=2.))
        self.assertEqual(len(self.path), 62)
        self.assertGreater(self.path[0][0], 128.1)
        self.assertAlmostEqual(self.path[30][1], 120.)
        self.assertAlmostEqual(self.path[30][3], 2.)
        self.assertEqual(self.path[-1][:3], (128.1, 100., .2))
        self.assertAlmostEqual(self.path[-1][3], 3.)

    def test_distinct_endpoint(self):
        self.move.cmd_SET_GCODE_OFFSET(Command(X=.2))
        self.move.cmd_G1(Command(X=127.9, Y=100.))
        self.path.clear()
        target = 127.9 + 1.e-8
        self.arcs.cmd_G3(Command(X=target, Y=100., J=10.))
        self.assertEqual(self.path, [(target + .2, 100., 0., 0.)])

    def test_rounded_center(self):
        self.move.cmd_G1(Command(X=100., Y=100.))
        self.path.clear()
        self.arcs.cmd_G3(Command(I=.1, J=10.))
        self.assertEqual(len(self.path), 62)
        self.assertAlmostEqual(self.path[30][0], 100.2)
        self.assertAlmostEqual(self.path[30][1], 120.)

    def test_small_yz_helix(self):
        self.arcs.cmd_G19(None)
        self.arcs.cmd_G2(Command(K=.1, X=.3))
        self.assertEqual(len(self.path), 3)
        self.assertLess(self.path[0][1], 0.)
        self.assertGreater(self.path[1][1], 0.)
        self.assertEqual(self.path[-1], (.3, 0., 0., 0.))

    def test_g18_compatibility(self):
        self.move.cmd_G1(Command(X=110., Y=100., Z=20.))
        self.arcs.cmd_G18(None)
        self.path.clear()
        # The current XZ convention takes the 270 degree path.
        self.arcs.cmd_G3(Command(X=100., Z=10., I=-10., K=0.))
        self.assertEqual(len(self.path), 47)
        self.assertGreater(self.path[0][2], 20.)
        self.assertEqual(self.path[-1], (100., 100., 10., 0.))
        self.path.clear()
        self.arcs.cmd_G3(Command(K=.1))
        self.assertEqual(self.path, [(100., 100., 10., 0.)])


if __name__ == '__main__':
    unittest.main()
