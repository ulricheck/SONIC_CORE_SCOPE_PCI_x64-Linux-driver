#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The one word a client may write directly, in simulation. Needs the imported DSP files, no card:  python3 tests/test_poke.py"""
import os
import sys
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_boards import DSP_DIR, boot, pulsard  # noqa: E402

TCOUNT = 0xC40D


class Poke(unittest.TestCase):
    def setUp(self):
        b, ok, handles = boot("scope", pcm=True)
        self.assertTrue(ok)
        self.g = pulsard.Graph(b, DSP_DIR, 44100, handles)
        self.sent = []
        self.g.b.set_value = lambda dsp, addr, v: self.sent.append((dsp, addr, v))

    def test_clears_the_longest_time_of_one_dsp(self):
        self.g.poke(3, TCOUNT, 0)
        self.assertEqual(self.sent, [(3, TCOUNT, 0)])

    def test_also_with_modules_on_it(self):                               # their time is what is measured
        self.g.load("MIX2.dsp", 3)
        self.sent.clear()
        self.g.poke(3, TCOUNT, 0)
        self.assertEqual(self.sent, [(3, TCOUNT, 0)])

    def test_nothing_else(self):
        for dsp, addr, value in ((3, TCOUNT - 1, 0), (3, TCOUNT + 1, 0), (3, 0xC400, 0), (3, 0xC406, 0), (3, TCOUNT, 1), (3, TCOUNT, -1), (-1, TCOUNT, 0), (len(self.g.rack.dsp), TCOUNT, 0)):
            self.assertRaises(pulsard.GraphError, self.g.poke, dsp, addr, value)
        self.assertEqual(self.sent, [])

    def test_is_offered_and_changes_no_project(self):
        before = self.g.status()
        self.assertEqual(before["poke"], [TCOUNT])
        self.g.poke(3, TCOUNT, 0)
        self.assertEqual(self.g.status(), before)
        self.assertNotIn("poke", pulsard.MUTATING)


if __name__ == "__main__":
    unittest.main()
