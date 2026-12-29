#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Many words of the DSPs in one request, in simulation. Needs the imported DSP files, no card:  python3 tests/test_peek_many.py"""
import os
import sys
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_boards import DSP_DIR, boot, pulsard  # noqa: E402


class PeekMany(unittest.TestCase):
    def setUp(self):
        b, ok, handles = boot("scope", pcm=True)
        self.assertTrue(ok)
        self.g, self.asked = pulsard.Graph(b, DSP_DIR, 44100, handles), []
        def value(dsp, addr):
            self.asked.append((dsp, addr))
            return dsp * 0x10000 + addr
        self.g.b.get_value = value

    def test_in_their_order(self):
        self.assertEqual(self.g.peek_many([[3, 0xC100], [1, 0xC200], [3, 0xC100]]), [0x3C100, 0x1C200, 0x3C100])

    def test_stops_when_the_time_is_over(self):                 # nobody else can use the card meanwhile
        now = [0.0]
        clock, pulsard.time.monotonic = pulsard.time.monotonic, lambda: now.__setitem__(0, now[0] + .001) or now[0]
        try:
            got = self.g.peek_many([[1, 0xC100 + k] for k in range(100)], .005)
        finally:
            pulsard.time.monotonic = clock
        self.assertTrue(1 <= len(got) <= 6 and len(self.asked) == len(got))

    def test_refuses(self):
        for at in ([[14, 0xC100]], [[-1, 0xC100]], [[1, -1]], [[1, 0x10000]]):
            self.assertRaises(pulsard.GraphError, self.g.peek_many, at)
        self.assertEqual(self.asked, [])
        self.assertTrue(self.g.status()["peek_many"])


if __name__ == "__main__":
    unittest.main()
