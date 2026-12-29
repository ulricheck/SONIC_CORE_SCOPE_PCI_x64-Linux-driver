#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Control outputs that a DSP writes into the card's memory for the PC, in simulation. Needs the imported DSP files, no
card:  python3 tests/test_host_values.py"""
import os
import sys
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_boards import DSP_DIR, boot, pulsard  # noqa: E402

SRAM = 0x20000


class HostValues(unittest.TestCase):
    def setUp(self):
        b, ok, handles = boot("scope", pcm=True)
        self.assertTrue(ok)
        self.g = pulsard.Graph(b, DSP_DIR, 44100, handles)
        self.bar = b.bar

    def lists(self, nid, out):
        return self.g.nodes[nid].mod.exports.get(out, [])

    def test_sends_and_reads(self):
        m = self.g.load("VUMETER.dsp", 4, "m")
        a, b = self.g.export(m, 0), self.g.export(m, 1)
        self.assertNotEqual(a, b)
        for w in (a, b):
            self.assertTrue(0x1000 <= w < 0x2000)                # not the answers of the DSPs, not the licence check's word
        self.assertEqual(self.lists(m, 0), [0x63E00000 | a])
        self.bar.w[SRAM + a], self.bar.w[SRAM + b] = 0x40000000, 0xC0000000
        self.assertEqual(self.g.read_words([b, a]), [0xC0000000, 0x40000000])
        self.assertEqual(self.g.export(m, 0), a)                 # asked twice it is one word
        self.assertTrue(self.g.status()["host_values"])

    def test_starts_with_the_value_of_now(self):                 # a DSP sends changes only
        m = self.g.load("VUMETER.dsp", 4, "m")
        self.g.b.get_value = lambda dsp, addr: 1234
        self.assertEqual(self.g.read_words([self.g.export(m, 0)]), [1234])

    def test_the_value_sent_meanwhile_wins(self):
        m = self.g.load("VUMETER.dsp", 4, "m")
        def sent(dsp, addr):
            self.bar.w[SRAM + 0x1000] = 77
            return 1234
        self.g.b.get_value = sent
        self.assertEqual(self.g.read_words([self.g.export(m, 0)]), [77])

    def test_ends(self):
        m = self.g.load("VUMETER.dsp", 4, "m")
        free = len(self.g.host_words.free)
        w = self.g.export(m, 0)
        self.g.unexport(m, 0)
        self.assertEqual((self.lists(m, 0), len(self.g.host_words.free)), ([], free))
        self.assertRaises(pulsard.GraphError, self.g.read_words, [w])
        w = self.g.export(m, 1)
        self.g.unload(m)                                         # takes its words along
        self.assertEqual(len(self.g.host_words.free), free)
        self.assertRaises(pulsard.GraphError, self.g.read_words, [w])

    def test_goes_on_beside_a_reader_on_the_dsp(self):
        a, b = self.g.load("VUMETER.dsp", 4, "a"), self.g.load("VUMETER.dsp", 4, "b")
        w = self.g.export(a, 0)
        self.g.connect(a, 0, b, 1)
        self.g.disconnect(b, 1)
        self.assertEqual(self.lists(a, 0), [0x63E00000 | w])

    def test_refuses(self):
        m, x = self.g.load("VUMETER.dsp", 4, "m"), self.g.load("MIX1.dsp", 4, "x")
        for nid, out in ((m, 2), (m, -1), (x, 0)):               # audio outputs cannot be sent this way
            self.assertRaises(pulsard.GraphError, self.g.export, nid, out)
        self.assertRaises(pulsard.GraphError, self.g.read_words, [0x80B])


if __name__ == "__main__":
    unittest.main()
