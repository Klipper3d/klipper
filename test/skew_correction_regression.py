#!/usr/bin/env python3
# Regression tests for skew measurements and G-code state
#
# Copyright (C) 2026  Madison Steiner
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import math
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'klippy'))
from extras import skew_correction


def command(**params):
    cmd = Mock()
    cmd.get = cmd.get_int = params.get
    cmd.get_float = lambda key, **kw: params[key]
    cmd.error = RuntimeError
    return cmd


class TestSkew(unittest.TestCase):
    def setUp(self):
        config = Mock()
        config.get_prefix_sections.return_value = []
        self.skew = skew_correction.PrinterSkew(config)
        move = config.get_printer().lookup_object('gcode_move')
        self.reset = move.reset_last_position
        self.skew.skew_profiles['saved'] = dict(
            xy_skew=.1, xz_skew=.2, yz_skew=-.1)
        self.skew.cmd_SKEW_PROFILE(command(LOAD='saved'))
        self.reset.reset_mock()

    def test_partial_update_rejected(self):
        with self.assertRaises(RuntimeError):
            self.skew.cmd_SET_SKEW(command(XY='8,6,5', YZ='1,2'))
        self.assertEqual(self.skew.xy_factor, .1)
        self.assertEqual(self.skew.current_profile_name, 'saved')
        self.reset.assert_not_called()

    def test_invalid_measurements(self):
        for triple in ('nan,6,5', '-8,6,5', '1,1,1', '3,1,1'):
            with self.subTest(triple=triple), self.assertRaises(RuntimeError):
                self.skew.cmd_SET_SKEW(command(XZ=triple))
        with self.assertRaises(RuntimeError):
            self.skew.cmd_CALC_MEASURED_SKEW(command(AC=1., BD=1., AD=1.))
        self.assertEqual(self.skew.xz_factor, .2)
        self.reset.assert_not_called()

    def test_flat_measurements_keep_active_transform(self):
        # AC + BD = 2 AD or |AC - BD| = 2 AD in decimal. Binary
        # conversion can round a flat figure into a thin triangle.
        for triple in ('70.3,29.7,50', '0.1,0.2,0.15', '0.3,0.1,0.1',
                       '0.1,0.3,0.1', '8,6,7.01', '8,6,.99'):
            with self.subTest(triple=triple):
                self.skew.cmd_SKEW_PROFILE(command(LOAD='saved'))
                self.reset.reset_mock()
                with self.assertRaises(RuntimeError):
                    self.skew.cmd_SET_SKEW(command(XY='8,6,5', YZ=triple))
                ac, bd, ad = map(float, triple.split(','))
                cmd = command(AC=ac, BD=bd, AD=ad)
                with self.assertRaises(RuntimeError):
                    self.skew.cmd_CALC_MEASURED_SKEW(cmd)
                cmd.respond_info.assert_not_called()
                self.assertEqual(self.skew.current_profile_name, 'saved')
                self.assertEqual(self.skew.xy_factor, .1)
                self.assertEqual(self.skew.xz_factor, .2)
                self.assertEqual(self.skew.yz_factor, -.1)
                self.reset.assert_not_called()

    def test_scale_and_small_skew(self):
        calc = skew_correction.calc_skew_factor
        for scale in (1.e-250, 1., 1.e250):
            with self.subTest(scale=scale):
                self.assertAlmostEqual(calc(8*scale, 6*scale, 5*scale),
                                       7. / 24., places=14)
                self.assertEqual(calc(8*scale, 8*scale, 5*scale), 0.)
                with self.assertRaises(ValueError):
                    calc(8*scale, 6*scale, 7*scale)
        # Swapping nearly equal diagonals reverses a small correction.
        delta = 2.**-45
        small = calc(128. + delta, 128., 64.)
        self.assertAlmostEqual(small / delta, 1. / (64. * math.sqrt(3.)),
                               places=15)
        self.assertEqual(calc(128., 128. + delta, 64.), -small)

    def test_remove_active_profile_keeps_factors(self):
        self.skew.cmd_SKEW_PROFILE(command(REMOVE='saved'))
        self.assertNotIn('saved', self.skew.skew_profiles)
        self.assertEqual(self.skew.get_status(0.)['current_profile_name'], '')
        self.assertEqual(self.skew.xy_factor, .1)
        self.assertEqual(self.skew.xz_factor, .2)
        self.assertEqual(self.skew.yz_factor, -.1)
        self.reset.assert_not_called()

    def test_remove_other_profile(self):
        self.skew.skew_profiles['other'] = dict(xy_skew=0., xz_skew=0.,
                                                yz_skew=0.)
        for name in ('other', 'missing'):
            self.skew.cmd_SKEW_PROFILE(command(REMOVE=name))
            self.assertEqual(self.skew.current_profile_name, 'saved')
        self.reset.assert_not_called()

    def test_update_and_report(self):
        self.skew.cmd_SET_SKEW(command(XY='8,6,5', YZ='6,8,5'))
        self.reset.assert_called_once_with()
        self.assertEqual(self.skew.current_profile_name, '')
        self.assertEqual(self.skew.xz_factor, .2)
        # These diagonals give cos(theta) = 7/25 and cot(theta) = 7/24.
        self.assertAlmostEqual(self.skew.xy_factor, 7. / 24.)
        self.assertAlmostEqual(self.skew.yz_factor, -7. / 24.)
        cmd = command(AC=8., BD=6., AD=5.)
        self.skew.cmd_CALC_MEASURED_SKEW(cmd)
        angle = '0.283794 radians, 16.26 degrees'
        self.assertIn(angle, cmd.respond_info.call_args[0][0])
        self.skew.cmd_GET_CURRENT_SKEW(cmd)
        report = cmd.respond_info.call_args[0][0]
        self.assertIn('XY Skew: ' + angle, report)
        self.assertIn('YZ Skew: -0.283794 radians, -16.26 degrees', report)

    def test_unknown_profile_and_clear(self):
        self.skew.cmd_SKEW_PROFILE(command(LOAD='missing'))
        self.assertEqual(self.skew.current_profile_name, 'saved')
        self.reset.assert_not_called()
        self.skew.cmd_SET_SKEW(command(CLEAR=1))
        self.assertEqual(self.skew.current_profile_name, '')
        self.reset.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
