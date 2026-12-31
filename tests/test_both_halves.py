#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""A value for a sync input is a pair of words, the DSP reads one in even and one in odd samples. Both have to go to the card in one
message: with two, a change could be heard as new, old, new. In simulation. Needs the imported DSP files, no card:
python3 tests/test_both_halves.py"""
import os
import sys
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_boards import DSP_DIR, boot, pulsard  # noqa: E402


class BothHalves(unittest.TestCase):
    board = "scope"

    def setUp(self):
        b, ok, handles = boot(self.board, pcm=True)
        self.assertTrue(ok)
        self.g = pulsard.Graph(b, DSP_DIR, 44100, handles)
        self.nid = self.g.load("LINVOL.dsp")
        self.g.set_value(self.nid, 0, 1)
        self.g.set_value(self.nid, 1, 1)
        self.sent = []
        self.g.b.fifo_send = lambda words: self.sent.append(list(words))

    def frames(self, *values):
        """What single commands would send for these (address, value)"""
        b, was, self.sent = self.g.b, self.sent, []
        for addr, v in values:
            b.set_value(self.g.nodes[self.nid].mod.dsp, addr, v)
        out, self.sent = self.sent, was
        return out

    def slot(self, i): return self.g.nodes[self.nid].mod.value_slots[i]

    def test_one_message_with_the_same_words_as_two(self):
        self.g.set_value(self.nid, 0, 0x12345678)
        a = self.slot(0)
        self.assertEqual(self.sent, [sum(self.frames((a, 0x12345678), (a + 1, 0x12345678)), [])])
        self.assertLessEqual(len(self.sent[0]), 62)                       # what the kernel takes at once

    def test_a_value_below_zero(self):
        self.g.set_value(self.nid, 0, -5)
        a = self.slot(0)
        self.assertEqual(self.sent, [sum(self.frames((a, 0xFFFFFFFB), (a + 1, 0xFFFFFFFB)), [])])

    def test_many_values_stay_pairs_in_their_order(self):
        self.g.set_many([[self.nid, 0, 7], [self.nid, 1, 7], [self.nid, 0, 8]])
        want = [sum(self.frames((self.slot(i), v), (self.slot(i) + 1, v)), []) for i, v in ((0, 7), (1, 7), (0, 8))]
        self.assertEqual(self.sent, want)

    def test_nothing_is_left_behind(self):
        self.g.set_value(self.nid, 0, 3)
        self.assertEqual(self.g.b.msgbuf, [])


class OnThePulsar2(BothHalves):
    board = "pulsar2"


class Async(unittest.TestCase):
    def test_a_single_word_stays_a_single_command(self):
        b, ok, handles = boot("scope", pcm=True)
        g = pulsard.Graph(b, DSP_DIR, 44100, handles)
        n = g.load("ASYN2SYN.dsp")
        g.set_value(n, 0, 0)
        sent = []
        g.b.fifo_send = lambda words: sent.append(list(words))
        g.set_value(n, 0, 9)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].count(9), 1)


if __name__ == "__main__":
    unittest.main()
