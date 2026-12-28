#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Which controls of a SCOPE device count as its panel. Needs no SCOPE files."""
import os
import sys
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import scope_device as sd  # noqa: E402


class Panel(unittest.TestCase):
    def setUp(self):
        self.addCleanup(sd._SURFACE_KEYS.clear)
        sd._SURFACE_KEYS.add("Synth/Surface")

    def test_below_a_surface(self):
        self.assertTrue(sd._under_surface("Synth/Surface/Cutoff"))

    def test_own_control_group_of_a_module(self):
        self.assertTrue(sd._under_surface("Module/ControlChild/Cutoff"))

    def test_presets_inside_stay_hidden(self):
        for key in ("Module/Mix 2/Cutoff", "Module/Filter/ControlChild/Cutoff", "Module/ControlChild", "Module/@Red",
                    "Module/ControlChild/Group/Cutoff"):
            self.assertFalse(sd._under_surface(key), key)


if __name__ == "__main__":
    unittest.main()
